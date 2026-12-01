import json
import unittest

from hermes_stubs import FakeApns

from postal.apns import ApnsClient, Credentials, Notification, ProviderToken, build_payload, encode_payload

CREDENTIALS = Credentials(key_id="KEY1", team_id="TEAM1", key_pem="pem")


def signer(calls):
    def sign(credentials, issued_at):
        calls.append(issued_at)
        return f"token-{len(calls)}"
    return sign


class PayloadTests(unittest.TestCase):
    def test_carries_what_the_app_needs_to_open_the_right_place(self):
        payload = build_payload(Notification(title="Hermes", body="Done", kind="turn", session_id="s1"), "srv-1")
        self.assertEqual(payload["aps"]["alert"], {"title": "Hermes", "body": "Done"})
        self.assertEqual(payload["aps"]["thread-id"], "s1")
        self.assertEqual(payload["postal"], {"kind": "turn", "session_id": "s1", "server": "srv-1"})

    def test_a_fixed_sentence_goes_as_a_key_the_app_translates(self):
        payload = build_payload(Notification(title="Hermes", body="", kind="turn", body_key="It failed."))
        self.assertEqual(payload["aps"]["alert"], {"title": "Hermes", "loc-key": "It failed."})

    def test_a_long_body_is_cut_to_fit_and_nothing_else_is(self):
        payload = build_payload(Notification(title="Météo", body="é🙂" * 4000, kind="cron", job_id="j1"), "srv-1")
        data = encode_payload(payload)
        self.assertLessEqual(len(data), 4096)
        decoded = json.loads(data)
        self.assertTrue(decoded["aps"]["alert"]["body"].endswith("…"))
        self.assertGreater(len(decoded["aps"]["alert"]["body"]), 500)
        self.assertEqual(decoded["postal"], {"kind": "cron", "job_id": "j1", "server": "srv-1"})

    def test_a_short_body_is_left_alone(self):
        payload = build_payload(Notification(title="A", body="B", kind="message"))
        self.assertEqual(json.loads(encode_payload(payload))["aps"]["alert"]["body"], "B")


class ProviderTokenTests(unittest.TestCase):
    def test_is_reused_until_nearly_an_hour_old(self):
        now, calls = [1000.0], []
        token = ProviderToken(CREDENTIALS, clock=lambda: now[0], sign=signer(calls))
        self.assertEqual(token.value(), "token-1")
        now[0] += 49 * 60
        self.assertEqual(token.value(), "token-1")
        now[0] += 2 * 60
        self.assertEqual(token.value(), "token-2")
        self.assertEqual(calls, [1000, 1000 + 51 * 60])


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.apns, self.signed = FakeApns(), []
        self.client = ApnsClient(CREDENTIALS, post=self.apns.post, sign=signer(self.signed))

    def send(self, token="aa", environment="development"):
        return self.client.send(device_token=token, topic="com.example.Postal", environment=environment, payload=b"{}")

    def test_sends_to_the_host_of_the_devices_environment(self):
        self.assertTrue(self.send(environment="development").ok)
        self.assertTrue(self.send(environment="production").ok)
        urls = [url for url, _, _ in self.apns.requests]
        self.assertEqual(urls, ["https://api.sandbox.push.apple.com/3/device/aa", "https://api.push.apple.com/3/device/aa"])
        headers = self.apns.requests[0][1]
        self.assertEqual(headers["authorization"], "bearer token-1")
        self.assertEqual(headers["apns-topic"], "com.example.Postal")
        self.assertEqual(headers["apns-push-type"], "alert")

    def test_reports_the_id_apple_gave(self):
        self.assertEqual(self.send().apns_id, "id-1")

    def test_a_dead_token_is_reported_as_gone(self):
        self.apns.answers["aa"] = (410, "Unregistered")
        self.apns.answers["bb"] = (400, "BadDeviceToken")
        self.apns.answers["cc"] = (400, "PayloadTooLarge")
        self.assertTrue(self.send("aa").gone)
        self.assertTrue(self.send("bb").gone)
        result = self.send("cc")
        self.assertFalse(result.ok or result.gone or result.retryable)
        self.assertEqual(result.reason, "PayloadTooLarge")

    def test_an_expired_provider_token_is_renewed_once(self):
        answers = iter([(403, "ExpiredProviderToken"), (200, "")])

        def post(url, headers, content):
            status, reason = next(answers)
            self.apns.requests.append((url, dict(headers), content))
            return status, {}, '{"reason": "%s"}' % reason

        client = ApnsClient(CREDENTIALS, post=post, sign=signer(self.signed))
        result = client.send(device_token="aa", topic="t", environment="production", payload=b"{}")
        self.assertTrue(result.ok)
        self.assertEqual([headers["authorization"] for _, headers, _ in self.apns.requests], ["bearer token-1", "bearer token-2"])

    def test_a_network_failure_can_be_tried_again(self):
        def post(url, headers, content):
            raise OSError("unreachable")

        result = ApnsClient(CREDENTIALS, post=post, sign=signer([])).send(
            device_token="aa", topic="t", environment="production", payload=b"{}")
        self.assertFalse(result.ok)
        self.assertTrue(result.retryable)
        self.assertIn("unreachable", result.reason)

    def test_a_busy_or_failing_service_can_be_tried_again(self):
        self.apns.answers["aa"] = (503, "ServiceUnavailable")
        self.assertTrue(self.send("aa").retryable)


if __name__ == "__main__":
    unittest.main()
