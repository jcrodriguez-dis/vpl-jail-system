import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from vpl_usage_report import (
    DNSLookupCache,
    analyze_lines,
    main,
    parse_request_log_line,
    parse_time_bound,
    render_report,
    reverse_dns_lookup,
)


class ParseRequestLogLineTests(unittest.TestCase):
    def test_parses_record_without_details(self):
        record = parse_request_log_line(
            "2026-10-09 18:17:58 | 192.0.2.10 | s | available\n"
        )

        self.assertEqual(record.timestamp, datetime(2026, 10, 9, 18, 17, 58))
        self.assertEqual(record.client_ip, "192.0.2.10")
        self.assertTrue(record.secure)
        self.assertEqual(record.request, "available")
        self.assertEqual(record.details, "")
        self.assertEqual(record.servername, "")

    def test_parses_optional_details(self):
        record = parse_request_log_line(
            "2026-10-09 18:21:25 | 192.0.2.11 | n | running | task-1 RUNNING"
        )

        self.assertFalse(record.secure)
        self.assertEqual(record.details, "task-1 RUNNING")

    def test_rejects_invalid_record(self):
        with self.assertRaisesRegex(ValueError, "TLS field"):
            parse_request_log_line(
                "2026-10-09 18:21:25 | 192.0.2.11 | maybe | running"
            )

    def test_parses_servername_with_and_without_details(self):
        for details in ("", " | task-1"):
            with self.subTest(details=details):
                record = parse_request_log_line(
                    "2026-10-09 18:21:25 | moodle.example.edu"
                    " | 192.0.2.11 | s | request" + details + "\n"
                )
                self.assertEqual(record.servername, "moodle.example.edu")
                self.assertEqual(record.client_ip, "192.0.2.11")
                self.assertTrue(record.secure)
                self.assertEqual(record.request, "request")
                self.assertEqual(record.details, "task-1" if details else "")

    def test_parses_empty_servername(self):
        for client_ip, request in (
            ("2001:db8::1", "available"), ("local", "Clean task"),
        ):
            with self.subTest(client_ip=client_ip):
                record = parse_request_log_line(
                    "2026-10-09 18:21:25 |  | {} | n | {}\n".format(
                        client_ip, request,
                    )
                )
                self.assertEqual(record.servername, "")
                self.assertEqual(record.client_ip, client_ip)
                self.assertEqual(record.request, request)
                self.assertFalse(record.secure)

    def test_parses_previous_trailing_servername_format(self):
        record = parse_request_log_line(
            "2026-10-09 18:21:25 | 192.0.2.11 | s | request"
            " | task-1 | servername=moodle.example.edu\n"
        )
        self.assertEqual(record.servername, "moodle.example.edu")
        self.assertEqual(record.details, "task-1")

    def test_rejects_invalid_new_format_fields(self):
        for fields, reason in (
            ("moodle.example.edu | 192.0.2.11 | maybe | request", "TLS field"),
            ("moodle.example.edu |  | s | request", "missing client"),
            ("moodle.example.edu | 192.0.2.11 | s | ", "missing request"),
        ):
            with self.subTest(fields=fields):
                with self.assertRaisesRegex(ValueError, reason):
                    parse_request_log_line("2026-10-09 18:21:25 | " + fields)

    def test_preserves_legacy_details_with_separators(self):
        record = parse_request_log_line(
            "2026-10-09 18:21:25 | 192.0.2.11 | n | running"
            " | task-1 | RUNNING"
        )
        self.assertEqual(record.details, "task-1 | RUNNING")
        self.assertEqual(record.servername, "")


class AnalyzeLinesTests(unittest.TestCase):
    def test_summarizes_api_and_maintenance_records(self):
        stats = analyze_lines([
            "2026-10-09 18:17:58 | 192.0.2.10 | s | request | task-1\n",
            "2026-10-09 18:18:00 | 192.0.2.10 | n | running | task-1 RUNNING\n",
            "2026-10-09 18:19:00 | local | n | Clean task | task-1\n",
            "not a request log line\n",
        ])

        self.assertEqual(stats.records, 3)
        self.assertEqual(stats.api_requests, 2)
        self.assertEqual(stats.task_starts, 1)
        self.assertEqual(stats.maintenance_events, 1)
        self.assertEqual(stats.tls_requests, 1)
        self.assertEqual(stats.plain_requests, 1)
        self.assertEqual(stats.client_counts["192.0.2.10"], 2)
        self.assertEqual(stats.malformed_lines, 1)

    def test_date_bounds_include_the_entire_until_day(self):
        stats = analyze_lines(
            [
                "2026-10-09 00:00:00 | 192.0.2.10 | s | request\n",
                "2026-10-10 23:59:59 | 192.0.2.10 | s | request\n",
                "2026-10-11 00:00:00 | 192.0.2.10 | s | request\n",
            ],
            since=parse_time_bound("2026-10-09"),
            until=parse_time_bound("2026-10-10"),
        )

        self.assertEqual(stats.api_requests, 2)

    def test_csv_export_contains_normalized_records(self):
        output = io.StringIO()
        writer = csv.writer(output)
        stats = analyze_lines(
            ["2026-10-09 18:17:58 | local | n | Clean task | task-1\n"],
            csv_writer=writer,
        )

        self.assertEqual(stats.maintenance_events, 1)
        self.assertEqual(
            output.getvalue().strip(),
            "2026-10-09 18:17:58,local,,no,Clean task,task-1,maintenance,",
        )

    def test_reverse_dns_is_cached_and_written_to_csv(self):
        output = io.StringIO()
        writer = csv.writer(output)
        lines = [
            "2026-10-09 18:17:58 | 192.0.2.10 | s | request | task-1\n",
            "2026-10-09 18:18:00 | 192.0.2.10 | n | running | task-1 RUNNING\n",
        ]
        cache = DNSLookupCache(Path(tempfile.gettempdir()) / "unused-dns-cache")

        with patch(
            "vpl_usage_report.socket.gethostbyaddr",
            return_value=("student.example.edu.", [], ["192.0.2.10"]),
        ) as gethostbyaddr:
            stats = analyze_lines(
                lines,
                csv_writer=writer,
                resolve_hostnames=True,
                dns_cache=cache,
            )

        self.assertEqual(stats.hostnames, {"192.0.2.10": "student.example.edu"})
        self.assertEqual(cache.entries["192.0.2.10"][0], "student.example.edu")
        self.assertEqual(gethostbyaddr.call_count, 1)
        self.assertIn(
            "2026-10-09 18:17:58,192.0.2.10,student.example.edu,yes,request,task-1,request,",
            output.getvalue(),
        )

    def test_counts_servers_independently_of_client_ips_and_dns(self):
        output = io.StringIO()
        with patch(
            "vpl_usage_report.socket.gethostbyaddr",
            return_value=("proxy.example.edu", [], ["192.0.2.10"]),
        ):
            stats = analyze_lines([
                "2026-10-09 18:17:58 | moodle-a.example.edu"
                " | 192.0.2.10 | s | request | task-1\n",
                "2026-10-09 18:18:00 | moodle-b.example.edu"
                " | 192.0.2.10 | s | running | task-1 RUNNING\n",
                "2026-10-09 18:18:01 | moodle-a.example.edu"
                " | 192.0.2.11 | n | available\n",
                "2026-10-09 18:18:02 | 192.0.2.11 | n | available\n",
                "2026-10-09 18:19:00 | local | n | Clean task | task-1\n",
            ], csv_writer=csv.writer(output), resolve_hostnames=True)
        self.assertEqual({
            key: server.api_requests for key, server in stats.servers.items()
        }, {
            ("servername", "moodle-a.example.edu"): 2,
            ("servername", "moodle-b.example.edu"): 1,
            ("ip", "192.0.2.11"): 1,
        })
        self.assertEqual(stats.api_requests, 4)
        rows = list(csv.reader(io.StringIO(output.getvalue())))
        self.assertEqual(rows[0][2], "proxy.example.edu")
        self.assertEqual(rows[0][-1], "moodle-a.example.edu")
        self.assertEqual(rows[-1][-1], "")

    def test_measures_request_and_directrun_lifetimes_by_starting_server(self):
        stats = analyze_lines([
            "2026-10-09 18:00:00 | moodle.example.edu"
            " | 192.0.2.10 | s | request | p1000_abc\n",
            "2026-10-09 18:00:10 | moodle.example.edu"
            " | 192.0.2.11 | s | directrun | p1001_def\n",
            "2026-10-09 18:00:20 | 192.0.2.12 | n | directrun | p1002_ghi\n",
            "2026-10-09 18:00:30 | moodle.example.edu"
            " | 192.0.2.10 | s | running | p1000_abc NOT RUNNING\n",
            "2026-10-09 18:01:00 |  | local | n | Clean task | p1000_abc\n",
            "2026-10-09 18:02:10 | local | n | Clean task | p1001_def\n",
            "2026-10-09 18:02:20 | local | n | Clean zombie task | p1002\n",
            "2026-10-09 18:03:00 | local | n | Clean task | p1001_def\n",
        ])
        server = stats.servers[("servername", "moodle.example.edu")]
        fallback = stats.servers[("ip", "192.0.2.12")]
        self.assertEqual(server.api_requests, 3)
        self.assertEqual(server.task_starts, 2)
        self.assertEqual(server.measured_tasks, 2)
        self.assertEqual(server.total_task_seconds, 180)
        self.assertEqual(server.average_task_seconds, 90)
        self.assertEqual(fallback.task_starts, 1)
        self.assertEqual(fallback.measured_tasks, 1)
        self.assertEqual(fallback.total_task_seconds, 120)
        self.assertEqual(stats.task_starts, 3)
        self.assertEqual(stats.measured_tasks, 3)
        self.assertEqual(stats.total_task_seconds, 300)
        self.assertEqual(stats.average_task_seconds, 100)

    def test_lifetimes_include_cleanup_after_until_but_not_older_starts(self):
        output = io.StringIO()
        stats = analyze_lines([
            "2026-10-08 23:59:00 | 192.0.2.10 | s | request | p1000_abc\n",
            "2026-10-09 00:01:00 | 192.0.2.11 | n | directrun | p1001_def\n",
            "2026-10-09 00:02:00 | local | n | Clean task | p1000_abc\n",
            "2026-10-10 00:01:00 | local | n | Clean task | p1001_def\n",
            "2026-10-10 00:02:00 | 192.0.2.12 | n | request | p1002_ghi\n",
            "2026-10-10 00:03:00 | local | n | Clean task | p1002_ghi\n",
        ], since=parse_time_bound("2026-10-09"),
            until=parse_time_bound("2026-10-09"), csv_writer=csv.writer(output))
        self.assertEqual(stats.records, 2)
        self.assertEqual(stats.api_requests, 1)
        self.assertEqual(stats.maintenance_events, 1)
        self.assertEqual(stats.task_starts, 1)
        self.assertEqual(stats.measured_tasks, 1)
        self.assertEqual(stats.total_task_seconds, 86400)
        self.assertEqual(stats.average_task_seconds, 86400)
        self.assertEqual(set(stats.servers), {("ip", "192.0.2.11")})
        self.assertEqual(len(list(csv.reader(io.StringIO(output.getvalue())))), 2)

    def test_reused_prisoner_ids_do_not_match_old_cleanup_to_new_task(self):
        stats = analyze_lines([
            "2026-10-09 18:00:00 | old.example.edu"
            " | 192.0.2.10 | s | request | p1000_abc\n",
            "2026-10-09 18:01:00 | new.example.edu"
            " | 192.0.2.11 | s | directrun | p1000_def\n",
            "2026-10-09 18:01:10 | local | n | Clean task | p1000_abc\n",
            "2026-10-09 18:02:00 | local | n | Clean zombie task | p1000\n",
            "2026-10-09 18:03:00 | new.example.edu"
            " | 192.0.2.11 | s | request | p1000_def\n",
            "2026-10-09 18:04:00 | local | n | Clean task | p1000_def\n",
        ])
        old = stats.servers[("servername", "old.example.edu")]
        new = stats.servers[("servername", "new.example.edu")]
        self.assertEqual(old.task_starts, 1)
        self.assertEqual(old.measured_tasks, 0)
        self.assertIsNone(old.average_task_seconds)
        self.assertEqual(new.task_starts, 2)
        self.assertEqual(new.measured_tasks, 2)
        self.assertEqual(new.total_task_seconds, 120)

    def test_out_of_range_reuse_prevents_matching_obsolete_selected_start(self):
        stats = analyze_lines([
            "2026-10-09 18:00:00 | 192.0.2.10 | s | request | p1000_abc\n",
            "2026-10-10 18:00:00 | 192.0.2.11 | s | request | p1000_def\n",
            "2026-10-10 18:01:00 | local | n | Clean task | p1000_def\n",
        ], until=parse_time_bound("2026-10-09"))
        self.assertEqual(stats.task_starts, 1)
        self.assertEqual(stats.measured_tasks, 0)

    def test_missing_or_invalid_pairs_are_not_zero_duration_samples(self):
        stats = analyze_lines([
            "2026-10-09 18:00:00 | local | n | Clean task | p1000_abc\n",
            "2026-10-09 18:01:00 | 192.0.2.10 | s | request | p1000_abc\n",
            "2026-10-09 18:02:00 | 192.0.2.10 | s | directrun\n",
            "2026-10-09 18:03:00 | local | n | Clean task | p1001_def\n",
            "2026-10-09 18:04:00 | 192.0.2.10 | s | request | p1002_ghi\n",
            "2026-10-09 18:04:00 | local | n | Clean task | p1002_ghi\n",
        ])
        self.assertEqual(stats.task_starts, 3)
        self.assertEqual(stats.measured_tasks, 1)
        self.assertEqual(stats.total_task_seconds, 0)
        self.assertEqual(stats.average_task_seconds, 0)
        report = render_report(stats, Path("requests.log"), None, None, 10, False)
        self.assertIn("Task starts without a matched cleanup: 2", report)
        self.assertIn("Average task lifetime (start to cleanup): 0.00 s", report)

    def test_lifetime_events_are_processed_in_timestamp_order(self):
        stats = analyze_lines([
            "2026-10-09 18:02:00 | local | n | Clean task | p1000_abc\n",
            "2026-10-09 18:00:00 | 192.0.2.10 | s | request | p1000_abc\n",
        ])
        self.assertEqual(stats.measured_tasks, 1)
        self.assertEqual(stats.total_task_seconds, 120)

    def test_server_report_uses_ip_dns_fallback_and_ranks_by_task_starts(self):
        with patch(
            "vpl_usage_report.socket.gethostbyaddr",
            return_value=("proxy.example.edu", [], ["192.0.2.10"]),
        ):
            stats = analyze_lines([
                "2026-10-09 18:00:00 | moodle.example.edu"
                " | 192.0.2.10 | s | available\n",
                "2026-10-09 18:00:01 | moodle.example.edu"
                " | 192.0.2.10 | s | running | p1000_abc RUNNING\n",
                "2026-10-09 18:00:02 |  | 192.0.2.10 | s | directrun | p1001_def\n",
                "2026-10-09 18:01:02 | local | n | Clean task | p1001_def\n",
            ], resolve_hostnames=True)
        report = render_report(stats, Path("requests.log"), None, None, 10, True)
        self.assertIn(
            "192.0.2.10 (proxy.example.edu): 1 requests; 1 task starts; "
            "1 matched cleanups; total lifetime 60.00 s; average lifetime 60.00 s",
            report,
        )
        self.assertIn(
            "moodle.example.edu: 2 requests; 0 task starts; 0 matched cleanups; "
            "total lifetime N/A; average lifetime N/A", report,
        )
        self.assertNotIn("moodle.example.edu (proxy.example.edu)", report)
        self.assertLess(report.index("192.0.2.10 ("), report.index("moodle.example.edu:"))
        limited = render_report(stats, Path("requests.log"), None, None, 1, True)
        self.assertNotIn("moodle.example.edu:", limited)

    def test_fallback_ips_remain_separate_with_same_dns_name(self):
        with patch(
            "vpl_usage_report.socket.gethostbyaddr",
            return_value=("proxy.example.edu", [], ["192.0.2.10"]),
        ):
            stats = analyze_lines([
                "2026-10-09 18:00:00 | 192.0.2.10 | s | request\n",
                "2026-10-09 18:00:01 | 192.0.2.11 | s | directrun\n",
                "2026-10-09 18:00:02 | 192.0.2.10"
                " | 192.0.2.11 | s | available\n",
            ], resolve_hostnames=True)
        self.assertEqual(len(stats.servers), 3)
        self.assertEqual(stats.servers[("ip", "192.0.2.10")].task_starts, 1)
        self.assertEqual(stats.servers[("ip", "192.0.2.11")].task_starts, 1)
        self.assertEqual(
            stats.servers[("servername", "192.0.2.10")].task_starts, 0,
        )

    def test_reverse_dns_failure_falls_back_to_ip(self):
        with patch(
            "vpl_usage_report.socket.gethostbyaddr",
            side_effect=OSError("no PTR record"),
        ):
            stats = analyze_lines(
                ["2026-10-09 18:17:58 | 192.0.2.10 | s | request\n"],
                resolve_hostnames=True,
            )

        self.assertIsNone(stats.hostnames["192.0.2.10"])
        report = render_report(stats, Path("requests.log"), None, None, 10, True)
        self.assertIn("192.0.2.10: 1 requests; 1 task starts", report)
        self.assertIn("Average task lifetime (start to cleanup): N/A", report)

    def test_reverse_dns_rejects_non_ip_client_values_without_lookup(self):
        with patch("vpl_usage_report.socket.gethostbyaddr") as gethostbyaddr:
            self.assertIsNone(reverse_dns_lookup("not-an-ip"))
        gethostbyaddr.assert_not_called()

    def test_dns_cache_persists_unexpired_lookups(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            cache_path = Path(temporary_directory) / "dns_cache"
            cache = DNSLookupCache(cache_path)
            with patch(
                "vpl_usage_report.socket.gethostbyaddr",
                return_value=("student.example.edu.", [], ["192.0.2.10"]),
            ) as gethostbyaddr:
                self.assertEqual(
                    cache.lookup("192.0.2.10"), "student.example.edu"
                )
            cache.save()

            loaded_cache = DNSLookupCache(cache_path)
            loaded_cache.load()
            with patch("vpl_usage_report.socket.gethostbyaddr") as gethostbyaddr:
                self.assertEqual(
                    loaded_cache.lookup("192.0.2.10"), "student.example.edu"
                )
            gethostbyaddr.assert_not_called()
            self.assertEqual(
                cache_path.parent.stat().st_mode & 0o777,
                0o700,
            )
            self.assertEqual(cache_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(gethostbyaddr.call_count, 0)

    def test_expired_dns_cache_entry_is_refreshed(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            cache_path = Path(temporary_directory) / "dns_cache"
            cache_path.write_text(
                json.dumps({
                    "192.0.2.10": {
                        "hostname": "old.example.edu",
                        "expires_at": 0,
                    }
                }),
                encoding="utf-8",
            )
            cache = DNSLookupCache(cache_path)
            cache.load()
            with patch(
                "vpl_usage_report.socket.gethostbyaddr",
                return_value=("new.example.edu.", [], ["192.0.2.10"]),
            ) as gethostbyaddr:
                self.assertEqual(cache.lookup("192.0.2.10"), "new.example.edu")

        gethostbyaddr.assert_called_once_with("192.0.2.10")
        self.assertTrue(cache.dirty)


class CommandLineTests(unittest.TestCase):
    def test_cli_reports_servername_without_reverse_dns(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            log_file = directory / "requests.log"
            csv_file = directory / "report.csv"
            log_file.write_text(
                "2026-10-09 18:17:58 | moodle.example.edu"
                " | 192.0.2.10 | s | request | task-1\n",
                encoding="utf-8",
            )
            stdout = io.StringIO()
            with patch("vpl_usage_report.socket.gethostbyaddr") as lookup:
                with redirect_stdout(stdout):
                    result = main([
                        str(log_file), "--csv-out", str(csv_file),
                        "--no-reverse-dns", "--top-servers", "1",
                    ])
            lookup.assert_not_called()
            self.assertEqual(result, 0)
            self.assertIn("moodle.example.edu: 1", stdout.getvalue())
            with csv_file.open(encoding="utf-8", newline="") as source:
                rows = list(csv.DictReader(source))
            self.assertEqual(rows[0]["servername"], "moodle.example.edu")
            self.assertEqual(rows[0]["details"], "task-1")
            self.assertEqual(rows[0]["hostname"], "")

    def test_cli_resolves_and_displays_hostnames_by_default(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            log_file = Path(temporary_directory) / "requests.log"
            log_file.write_text(
                "2026-10-09 18:17:58 | 192.0.2.10 | s | request | task-1\n",
                encoding="utf-8",
            )
            stdout = io.StringIO()

            with patch(
                "vpl_usage_report.DEFAULT_DNS_CACHE_PATH",
                Path(temporary_directory) / "dns_cache",
            ):
                with patch(
                    "vpl_usage_report.socket.gethostbyaddr",
                    return_value=("student.example.edu.", [], ["192.0.2.10"]),
                ):
                    with redirect_stdout(stdout):
                        result = main([str(log_file)])

            self.assertEqual(result, 0)
            self.assertIn(
                "192.0.2.10 (student.example.edu): 1", stdout.getvalue()
            )
            self.assertIn("Reverse DNS: enabled", stdout.getvalue())

    def test_cli_prints_report_and_writes_filtered_csv(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            log_file = directory / "requests.log"
            csv_file = directory / "report.csv"
            log_file.write_text(
                "2026-10-09 18:17:58 | 192.0.2.10 | s | request | task-1\n"
                "2026-10-10 18:17:58 | 192.0.2.11 | n | available\n"
                "2026-10-10 18:18:58 | local | n | Clean task | task-1\n",
                encoding="utf-8",
            )
            stdout = io.StringIO()

            with redirect_stdout(stdout):
                result = main([
                    str(log_file),
                    "--since",
                    "2026-10-09",
                    "--until",
                    "2026-10-09",
                    "--csv-out",
                    str(csv_file),
                    "--no-reverse-dns",
                    "--top-clients",
                    "1",
                ])

            self.assertEqual(result, 0)
            self.assertIn("API requests: 1", stdout.getvalue())
            self.assertIn("Task starts (request + directrun): 1", stdout.getvalue())
            self.assertIn("Tasks with matched cleanup: 1", stdout.getvalue())
            self.assertIn(
                "Total task lifetime (start to cleanup): 86460.00 s",
                stdout.getvalue(),
            )
            self.assertIn(
                "Average task lifetime (start to cleanup): 86460.00 s",
                stdout.getvalue(),
            )
            self.assertIn("CSV records written to", stdout.getvalue())
            with csv_file.open(encoding="utf-8", newline="") as source:
                self.assertEqual(len(list(csv.reader(source))), 2)


if __name__ == "__main__":
    unittest.main()
