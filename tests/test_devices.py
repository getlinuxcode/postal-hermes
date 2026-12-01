import unittest

from hermes_stubs import MemoryStore, device_params

from postal.devices import MAX_DEVICES, DeviceRegistry


class DeviceRegistryTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.now = [100.0]
        self.registry = DeviceRegistry(self.store, clock=lambda: self.now[0])

    def test_keeps_what_the_app_sent(self):
        device = self.registry.register(device_params(token="AB" * 32))
        self.assertEqual(device.token, "ab" * 32)
        self.assertEqual((device.bundle_id, device.environment, device.server_ref), ("com.example.Postal", "development", "srv-1"))
        # Another registry on the same store sees it: the gateway and the scheduler are separate processes.
        self.assertEqual([d.id for d in DeviceRegistry(self.store).all()], ["dev-1"])

    def test_refuses_what_it_cannot_use_and_names_the_field(self):
        for field, value in (("token", "not-hex"), ("token", "ab"), ("device_id", ""), ("device_id", "a b"),
                             ("bundle_id", "x/y"), ("environment", "staging"), ("name", "n" * 81), ("platform", 3)):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError) as raised:
                self.registry.register(device_params(**{field: value}))
            self.assertEqual(str(raised.exception), field)
        self.assertEqual(self.registry.all(), [])

    def test_registering_again_replaces_the_entry(self):
        self.registry.register(device_params(token="aa" * 32))
        self.registry.register(device_params(token="bb" * 32, name="Renamed"))
        (device,) = self.registry.all()
        self.assertEqual((device.token, device.name), ("bb" * 32, "Renamed"))

    def test_a_token_belongs_to_one_device(self):
        self.registry.register(device_params("before-reinstall"))
        self.registry.register(device_params("after-reinstall"))
        self.assertEqual([d.id for d in self.registry.all()], ["after-reinstall"])

    def test_the_oldest_devices_make_room(self):
        for index in range(MAX_DEVICES + 2):
            self.now[0] += 1
            self.registry.register(device_params(f"dev-{index}", token=f"{index:064x}"))
        ids = {d.id for d in self.registry.all()}
        self.assertEqual(len(ids), MAX_DEVICES)
        self.assertNotIn("dev-0", ids)
        self.assertNotIn("dev-1", ids)

    def test_unregistering_and_forgetting(self):
        self.registry.register(device_params("a", token="aa" * 32))
        self.registry.register(device_params("b", token="bb" * 32))
        self.assertTrue(self.registry.unregister("a"))
        self.assertFalse(self.registry.unregister("a"))
        self.registry.forget_token("bb" * 32)
        self.assertEqual(self.registry.all(), [])

    def test_survives_state_it_does_not_understand(self):
        self.store.values["devices"] = {"x": "junk", "y": {"id": "y"}, "z": {"id": "z", "token": "t", "bundle_id": "b",
                                                                              "environment": "production", "later_field": 1}}
        self.assertEqual([d.id for d in self.registry.all()], ["z"])


if __name__ == "__main__":
    unittest.main()
