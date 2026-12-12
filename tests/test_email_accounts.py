"""Multi-account email tests: fake IMAP/SMTP, never real deliveries."""
import json
import os
import ssl
import threading
from email.message import EmailMessage
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

from test_latency_regressions import OfflineCase
from tools.email_accounts import load_accounts, select_accounts, AccountError
from tools import mail_service as mail
from safety import SafetyGate


ACCOUNTS = [
    {"alias": "personal", "email": "personal@gmail.com", "password": "personal-app-secret"},
    {"alias": "work", "email": "work@gmail.com", "password": "work-app-secret", "smtp_port": 587},
]


class TestEmailAccounts(OfflineCase):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {"EMAIL_ACCOUNTS": json.dumps(ACCOUNTS), "DEFAULT_EMAIL_ACCOUNT": ""})
        env.start()
        self.addCleanup(env.stop)

    def mailbox_factory(self, failure=""):
        boxes = []
        def factory(*args, **kwargs):
            box = MagicMock()
            boxes.append(box)
            def login(username, password):
                box.username = username
                if username == failure:
                    raise mail.imaplib.IMAP4.error("authentication failed: " + password)
            box.login.side_effect = login
            box.select.return_value = ("OK", [b"2"])
            def uid(command, *params):
                if command == "search":
                    return "OK", [b"11 12"]
                message = EmailMessage()
                message["From"] = "sender@example.com"
                message["To"] = box.username
                message["Subject"] = "Message for " + box.username
                message["Date"] = "Wed, 09 Dec 2026 09:00:00 +0000"
                message.set_content("Account-specific body")
                return "OK", [(b"12 BODY", message.as_bytes())]
            box.uid.side_effect = uid
            return box
        return factory, boxes

    def test_accounts_are_listed_without_credentials(self):
        result = mail.list_email_accounts()
        self.assertEqual([a["account"] for a in result["accounts"]], ["personal", "work"])
        for secret in ("personal-app-secret", "work-app-secret"):
            self.assertNotIn(secret, json.dumps(result))
            self.assertNotIn(secret, repr(load_accounts()))
        self.assertEqual(select_accounts("WORK")[0].email, "work@gmail.com")
        self.assertEqual(select_accounts("work@gmail.com")[0].alias, "work")
        with self.assertRaises(AccountError):
            select_accounts("missing")

    def test_invalid_configuration_never_falls_back_to_wrong_account(self):
        with patch.dict(os.environ, {"EMAIL_ACCOUNTS": '{"password":"never-print-this"}'}):
            result = mail.list_email_accounts()
            self.assertFalse(result["ok"])
            self.assertNotIn("never-print-this", json.dumps(result))
        with patch.dict(os.environ, {"EMAIL_ACCOUNTS": json.dumps([ACCOUNTS[0], ACCOUNTS[0]])}):
            self.assertFalse(mail.list_email_accounts()["ok"])

    def test_legacy_config_and_old_gmail_urls_remain_supported(self):
        with patch.dict(os.environ, {"EMAIL_ACCOUNTS": "", "EMAIL_ADDRESS": "legacy@gmail.com", "EMAIL_PASSWORD": "secret"}):
            self.assertEqual(select_accounts("", sending=True)[0].email, "legacy@gmail.com")
        old = [{**ACCOUNTS[0], "imap_server": "https://mail.google.com/mail/u/0/", "smtp_server": "https://mail.google.com"}]
        with patch.dict(os.environ, {"EMAIL_ACCOUNTS": json.dumps(old)}):
            account = load_accounts()[0]
            self.assertEqual(account.imap_host, "imap.gmail.com")
            self.assertEqual(account.smtp_host, "smtp.gmail.com")

    def test_all_accounts_are_read_without_marking_messages_seen(self):
        factory, boxes = self.mailbox_factory()
        with patch.object(mail.imaplib, "IMAP4_SSL", side_effect=factory) as connect:
            result = mail.read_unread_emails(limit=5)
        self.assertTrue(result["ok"])
        self.assertEqual(result["unread_count"], 4)
        self.assertEqual({item["account"] for item in result["emails"]}, {"personal", "work"})
        self.assertEqual({box.username for box in boxes}, {"personal@gmail.com", "work@gmail.com"})
        for box in boxes:
            box.select.assert_called_once_with('"INBOX"', readonly=True)
            fetches = [c for c in box.uid.call_args_list if c.args[0] == "fetch"]
            self.assertTrue(all("BODY.PEEK" in c.args[2] for c in fetches))
            box.logout.assert_called_once()
        self.assertEqual(connect.call_args.kwargs["ssl_context"].verify_mode, ssl.CERT_REQUIRED)

    def test_one_failed_account_does_not_hide_other_results_or_leak_password(self):
        factory, _ = self.mailbox_factory(failure="work@gmail.com")
        with patch.object(mail.imaplib, "IMAP4_SSL", side_effect=factory):
            result = mail.read_unread_emails()
        self.assertTrue(result["ok"])
        self.assertTrue(result["partial"])
        self.assertEqual({item["account"] for item in result["emails"]}, {"personal"})
        self.assertNotIn("work-app-secret", json.dumps(result))

    def test_search_and_read_use_correct_account_and_stable_uid(self):
        factory, boxes = self.mailbox_factory()
        with patch.object(mail.imaplib, "IMAP4_SSL", side_effect=factory):
            result = mail.search_emails('invoice "December"', account="work")
            body = mail.read_email("12", account="work")
        self.assertEqual(len(boxes), 2)
        self.assertTrue(all(box.username == "work@gmail.com" for box in boxes))
        self.assertTrue(result["ok"])
        self.assertIn("Account-specific body", body["email"]["body"])
        search = boxes[0].uid.call_args_list[0].args
        self.assertEqual(search[3], b'"invoice \\"December\\""')
        self.assertEqual(boxes[1].uid.call_args.args[1], "12")

    def test_search_rejects_protocol_injection_before_connecting(self):
        with patch.object(mail.imaplib, "IMAP4_SSL") as connect:
            self.assertFalse(mail.search_emails("hello\r\nLOGOUT")["ok"])
            self.assertFalse(mail.read_unread_emails(folder="INBOX\nNOOP")["ok"])
        connect.assert_not_called()

    def test_sending_requires_one_account_or_explicit_default(self):
        with patch.object(mail.smtplib, "SMTP_SSL") as connect:
            result = mail.send_email("target@example.com", "Hello", "Body")
            self.assertFalse(result["ok"])
            self.assertIn("Choose a sending account", result["error"])
            self.assertFalse(mail.send_email("target@example.com", "Hello", "Body", account="all")["ok"])
        connect.assert_not_called()
        with patch.dict(os.environ, {"DEFAULT_EMAIL_ACCOUNT": "work"}):
            self.assertEqual(select_accounts("", sending=True)[0].alias, "work")

    def test_sending_from_work_uses_starttls_and_correct_sender_once(self):
        server = MagicMock()
        server.send_message.return_value = {}
        with patch.object(mail.smtplib, "SMTP", return_value=server), patch.object(mail.smtplib, "SMTP_SSL") as other:
            result = mail.send_email("target@example.com", "Hello", "Body", account="work")
        self.assertTrue(result["ok"])
        other.assert_not_called()
        server.starttls.assert_called_once()
        self.assertEqual(server.starttls.call_args.kwargs["context"].verify_mode, ssl.CERT_REQUIRED)
        server.login.assert_called_once_with("work@gmail.com", "work-app-secret")
        server.send_message.assert_called_once()
        message = server.send_message.call_args.args[0]
        self.assertEqual(message["From"], "work@gmail.com")
        self.assertEqual(server.send_message.call_args.kwargs["to_addrs"], ["target@example.com"])

    def test_send_disconnect_is_uncertain_and_never_retried(self):
        server = MagicMock()
        server.send_message.side_effect = OSError("private-server-details")
        with patch.object(mail.smtplib, "SMTP_SSL", return_value=server):
            result = mail.send_email("target@example.com", "Hello", "Body", account="personal")
        self.assertFalse(result["ok"])
        self.assertTrue(result["delivery_uncertain"])
        self.assertNotIn("private-server-details", result["error"])
        server.send_message.assert_called_once()

    def test_successful_send_survives_quit_failure_and_partial_send_is_reported(self):
        server = MagicMock()
        server.send_message.return_value = {}
        server.quit.side_effect = OSError("closed")
        with patch.object(mail.smtplib, "SMTP_SSL", return_value=server):
            self.assertTrue(mail.send_email("target@example.com", "Hello", "Body", "personal")["ok"])
        server.send_message.return_value = {"bad@example.com": (550, b"rejected")}
        with patch.object(mail.smtplib, "SMTP_SSL", return_value=server):
            result = mail.send_email("good@example.com,bad@example.com", "Hello", "Body", "personal")
        self.assertFalse(result["ok"])
        self.assertEqual(result["accepted"], ["good@example.com"])

    def test_check_connections_authenticates_without_sending(self):
        factory, _ = self.mailbox_factory()
        server = MagicMock()
        with patch.object(mail.imaplib, "IMAP4_SSL", side_effect=factory), \
             patch.object(mail.smtplib, "SMTP_SSL", return_value=server), patch.object(mail.smtplib, "SMTP", return_value=server):
            result = mail.check_email_connections()
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["accounts"]), 2)
        server.send_message.assert_not_called()

    def test_oauth2_uses_token_auth_without_password_login(self):
        config = [{**ACCOUNTS[0], "auth": "oauth2", "access_token_env": "TEST_MAIL_TOKEN"}]
        mailbox, server = MagicMock(), MagicMock()
        mailbox.select.return_value = ("OK", [])
        with patch.dict(os.environ, {"EMAIL_ACCOUNTS": json.dumps(config), "TEST_MAIL_TOKEN": "private-token"}), \
             patch.object(mail.imaplib, "IMAP4_SSL", return_value=mailbox), patch.object(mail.smtplib, "SMTP_SSL", return_value=server):
            self.assertTrue(mail.check_email_connections()["ok"])
            self.assertNotIn("private-token", json.dumps(mail.list_email_accounts()))
        mailbox.login.assert_not_called()
        server.login.assert_not_called()
        self.assertEqual(mailbox.authenticate.call_args.args[0], "XOAUTH2")
        self.assertEqual(server.auth.call_args.args[0], "XOAUTH2")

    def test_sender_ambiguity_is_resolved_before_yes_no_prompt(self):
        brain = self.brain()
        with patch.object(brain.safety_gate, "request_confirmation") as gate:
            result = brain._execute_tool_with_safety("send_email", {"to": "target@example.com", "subject": "Hello", "body": "Body"})
        self.assertFalse(result["ok"])
        gate.assert_not_called()


class TestShortConfirmation(OfflineCase):
    def test_spoken_and_display_prompt_are_only_yes_or_no(self):
        spoken, shown = [], []
        gate = SafetyGate(speak_fn=spoken.append, listen_confirm_fn=lambda _: True,
                          hud_prompt_fn=lambda active, message: shown.append((active, message)))
        approved, _ = gate.request_confirmation("delete_file_or_folder", {"path": "C:/a/very/long/path/file.blend"})
        self.assertTrue(approved)
        self.assertEqual(spoken, ["Yes or no?"])
        self.assertEqual(shown, [(True, "Yes or no?"), (False, "")])

    def test_typed_yes_and_no_bypass_the_command_queue(self):
        from main import JarvisApp
        for text, expected in (("yes", True), ("NO", False)):
            gate, waiting, result = SafetyGate(), threading.Event(), []
            gate.set_callbacks(hud_prompt_fn=lambda active, message: waiting.set() if active else None)
            worker = threading.Thread(target=lambda: result.append(gate.request_confirmation("empty_recycle_bin", {}, timeout_s=1)))
            worker.start()
            self.assertTrue(waiting.wait(1))
            app = NS(safety=gate, listener=MagicMock(), commands=MagicMock())
            JarvisApp.handle_user_command(app, text)
            worker.join(1)
            self.assertEqual(result[0][0], expected)
            app.commands.submit.assert_not_called()
        self.assertFalse(gate.resolve_text("yes"))
