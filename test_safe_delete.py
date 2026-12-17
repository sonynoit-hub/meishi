import asyncio
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import app
import mcp_tools
from lead_store import FetchOutcome, LeadStore, RecordConflict, SCHEMA


CONTACT = dict(date="2026-11-01", channel="email", status="contacted", note="private text")
URL = "https://example.org/start"
TARGET = "https://example.org/end"


class SafeDelete(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "temp.sqlite"
        self.enterContext(patch.object(app, "DB_PATH", self.path))
        self.enterContext(patch.object(app, "PASSWORD", ""))
        app.initialize()
        self.store = LeadStore(self.path, lambda url: FetchOutcome(True, final_url=TARGET))
        self.change = self.store.change_record
        item = self.store.submit("Sample", URL, "signal", "buyer")
        self.lead, self.run, self.company = (item[k] for k in ("lead_id", "run_id", "company_id"))
        self.log = self.store.update_status(record_id=self.lead, **CONTACT)["log"]["id"]

    def request(self, method, url, body=None, write=True):
        path, _, query = url.partition("?")
        headers = [(b"host", b"localhost"), (b"content-type", b"application/json")]
        if write:
            headers.append((b"x-meishi", b"1"))
        scope = dict(type="http", method=method, scheme="http", path=path, headers=headers,
                     query_string=query.encode(), asgi={"spec_version": "2.4"})
        messages = []

        async def send(message):
            messages.append(message)

        async def receive():
            return {"type": "http.request", "body": json.dumps(body).encode()}

        asyncio.run(app.app(scope, receive, send))
        data = b"".join(message.get("body", b"") for message in messages)
        return messages[0]["status"], json.loads(data) if data else None

    def test_group_restore_and_prior_deletions(self):
        self.change("contact_logs", self.log)
        self.change("companies", self.company)
        self.change("companies", self.company)
        app.initialize()
        self.assertEqual(self.store.list_leads(), [])
        self.assertEqual(self.store.list_records("runs"), [])
        self.assertNotIn(self.lead, self.store.export_leads_csv().decode())
        with self.assertRaises(RecordConflict):
            self.change("leads", self.lead, restore=True)
        with self.assertRaises(KeyError):
            self.store.update_lead(self.lead, segment="old")
        for key in (self.lead, self.run):
            with self.assertRaises(KeyError):
                self.store.update_status(record_id=key, **CONTACT)
        self.change("companies", self.company, restore=True)
        self.assertEqual(self.store.list_leads()[0]["latest_run_id"], self.run)
        self.assertEqual(self.store.contact_log(lead_id=self.lead), [])
        self.assertEqual(self.store.submit("Sample", TARGET, "signal", "buyer")["run_id"], self.run)
        self.change("contact_logs", self.log, restore=True)
        self.assertEqual(self.store.list_leads()[0]["last_contact"]["id"], self.log)

    def test_resubmit_and_alias_conflicts_are_atomic(self):
        self.change("leads", self.lead)
        for url in (TARGET, URL):
            new = self.store.submit("Sample", url, "signal", "buyer")
            self.assertNotEqual(new["lead_id"], self.lead)
            self.assertTrue(self.store.plan(read_only=True).empty)
            self.store.apply()
            with self.assertRaises(RecordConflict):
                self.change("leads", self.lead, restore=True)
            self.assertEqual(len(self.store.list_leads()), 1)
            self.change("leads", new["lead_id"])
        self.change("leads", self.lead, restore=True)
        self.assertEqual(self.store.status(self.run)["status"], "review")

    def test_writeback_skips_deleted_company_and_lead(self):
        self.change("companies", self.company)
        other = self.store.update_status(company="Sample", source_url=URL, **CONTACT)
        self.assertTrue(other["created"])
        self.assertNotEqual(self.lead, other["lead_id"])
        with self.assertRaises(RecordConflict):
            self.change("companies", self.company, restore=True)
        self.assertEqual(len(self.store.list_records("companies")), 1)

    def test_run_and_log_keys_can_be_reused(self):
        self.change("runs", self.run)
        with self.assertRaises(KeyError):
            self.store.retry(self.run)
        self.assertIsNone(self.store.list_leads()[0]["latest_run_id"])
        self.assertNotEqual(self.store.submit("Other", TARGET, "signal", "buyer")["lead_id"], self.lead)
        self.change("contact_logs", self.log)
        self.assertNotIn(b"private text", self.store.export_leads_csv())
        self.assertFalse(self.store.update_status(record_id=self.lead, **CONTACT)["deduped"])
        with self.assertRaises(RecordConflict):
            self.change("contact_logs", self.log, restore=True)

    def test_http_resources_and_guards(self):
        suppression = self.store.add_suppression("domain", "example.net", "manual")
        for resource, key in (("notes", "contact_logs:" + self.log), ("contact-logs", self.log),
                              ("runs", self.run), ("leads", self.lead), ("companies", self.company),
                              ("suppressions", suppression["id"])):
            with self.subTest(resource=resource):
                collection = "/api/" + resource
                path = collection + "/" + key
                self.assertEqual(self.request("DELETE", path, write=False)[0], 403)
                self.assertEqual(self.request("DELETE", path + "?hard=true")[0], 400)
                self.assertEqual(self.request("DELETE", path)[0], 200)
                self.assertEqual(self.request("GET", collection), (200, []))
                row, = self.request("GET", collection + "?include_deleted=true")[1]
                self.assertTrue(row.get("deleted_at") or row.get("removed_at"))
                self.assertEqual(self.request("POST", path + "/restore", write=False)[0], 403)
                self.assertEqual(self.request("POST", path + "/restore")[0], 200)
                self.assertEqual(self.request("GET", collection)[1][0]["id"], key)
        self.assertTrue(self.store.is_suppressed("hi@example.net"))

    def test_notes_do_not_leak_or_overwrite(self):
        key = "contact_logs:" + self.log
        self.change("notes", key)
        self.assertNotIn("private text", str(self.store.list_leads()))
        self.assertNotIn(b"private text", self.store.export_leads_csv())
        self.change("notes", key, restore=True)
        self.assertIn(b"private text", self.store.export_leads_csv())
        self.change("notes", key)
        self.change("notes", key, hard=True, confirm=True)
        self.assertEqual(self.store.list_records("notes", True), [])

    def test_cards_and_photos(self):
        key = str(uuid4())
        path = "/api/cards/" + key
        with app.database() as db:
            db.execute("INSERT INTO cards(id,status,notes) VALUES (?,'saved','memo')", (key,))
            db.execute("INSERT INTO photos VALUES (?,?)", (key, b"photo"))
        self.assertEqual(self.request("DELETE", path + "?hard=true")[0], 400)
        self.assertEqual(self.request("DELETE", path)[0], 204)
        app.initialize()
        self.assertEqual(self.request("GET", "/api/cards")[1], [])
        for suffix in ("", "/photo"):
            self.assertEqual(self.request("GET", path + suffix)[0], 404)
        self.assertEqual(self.request("POST", path + "/restore")[0], 200)
        self.assertEqual(self.request("GET", path)[1]["notes"], "memo")
        self.assertEqual(self.request("DELETE", path + "?hard=true&confirm=true")[0], 204)
        with app.database() as db:
            self.assertIsNone(db.execute("SELECT * FROM photos").fetchone())

    def test_bulk_atomic_and_permanent_cascade(self):
        path = "/api/companies"
        self.assertEqual(self.request("DELETE", path, [self.company])[0], 400)
        self.assertEqual(self.request("DELETE", path + "?confirm=true", [self.company, "missing"])[0], 404)
        self.assertEqual(len(self.store.list_leads()), 1)
        self.change("runs", self.run)
        self.assertEqual(self.request("DELETE", path + "?confirm=true&hard=true", [self.company])[0], 200)
        with app.database() as db:
            for table in ("companies", "leads", "contact_logs", "runs", "lead_aliases"):
                self.assertIsNone(db.execute(f"SELECT * FROM {table}").fetchone())
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_old_global_unique_constraints(self):
        path = self.path.with_name("legacy.sqlite")
        old = SCHEMA.replace("created_at TEXT NOT NULL\n);\nCREATE TABLE IF NOT EXISTS suppressions",
                             "created_at TEXT NOT NULL, UNIQUE (lead_id, contacted_on, channel, to_address)\n);"
                             "\nCREATE TABLE IF NOT EXISTS suppressions")
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(old)
            db.execute("CREATE UNIQUE INDEX leads_canonical_url_unique ON leads(canonical_url)")
            db.execute("INSERT INTO leads VALUES ('x',NULL,'Sample',?,?,'s','buyer','new',NULL,'1','1')", (URL, URL))
            db.execute("INSERT INTO contact_logs VALUES ('log','x','new','2026-11-01','email','','','','old','1')")
        store = LeadStore(path)
        store.ensure_schema()
        store.ensure_schema()
        self.assertEqual(store.contact_log(lead_id="x")[0]["note"], "old")
        store.change_record("contact_logs", "log")
        self.assertFalse(store.update_status(record_id="x", **CONTACT)["deduped"])
        store.change_record("leads", "x")
        self.assertTrue(store.update_status(source_url=URL, **CONTACT)["created"])

    def test_connector(self):
        def transport(request, timeout):
            self.assertEqual(request.get_header("X-meishi"), "1")
            self.assertTrue(request.get_header("Authorization"))
            calls.append((request.method, request.full_url))
            return io.BytesIO(b'{"id":"item"}')

        calls = []
        args = {"resource": "notes", "id": "cards:item"}
        mcp_tools.delete_record(dict(args, hard=True, confirm=True), "https://example.org", "pw", transport=transport)
        mcp_tools.restore_record(args, "https://example.org", "pw", transport=transport)
        url = "https://example.org/api/notes/cards%3Aitem"
        self.assertEqual(calls, [("DELETE", url + "?hard=true&confirm=true"), ("POST", url + "/restore")])

    def test_csv_review_skips_trash(self):
        from lead_store import report_submissions
        live = {"company": "Sample", "source_url": URL}
        report = report_submissions([live, dict(live, deleted_at="2026-01-01", run_id="trash")])
        self.assertNotIn("trash", report)
        self.assertIn("同じページの重複: 0", report)

    def test_bulk_connector_requires_confirmation(self):
        args = {"resource": "runs", "ids": [self.run]}
        with self.assertRaises(ValueError):
            mcp_tools.delete_records(args, "https://example.org")

        def transport(request, timeout):
            self.assertEqual(request.method, "DELETE")
            self.assertEqual(request.get_header("X-meishi"), "1")
            self.assertEqual(json.loads(request.data), args["ids"])
            self.assertEqual(request.full_url, "https://example.org/api/runs?confirm=true&hard=false")
            return io.BytesIO(b'{}')

        mcp_tools.delete_records(dict(args, confirm=True), "https://example.org", transport=transport)
