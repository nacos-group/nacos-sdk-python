import unittest

from v2.nacos.common.nacos_exception import NacosException
from v2.nacos.naming.model.instance import Instance


class InstanceHeartBeatTest(unittest.TestCase):
    def test_timeout_reads_timeout_metadata_key(self):
        instance = Instance(
            ip="127.0.0.1", port=8848,
            metadata={"preserved.heart.beat.timeout": "1000"},
        )
        self.assertEqual(instance.get_instance_heart_beat_timeout(), 1000)

    def test_timeout_shorter_than_interval_is_rejected(self):
        instance = Instance(
            ip="127.0.0.1", port=8848,
            metadata={"preserved.heart.beat.timeout": "1000"},
        )
        with self.assertRaises(NacosException):
            instance.check_instance_is_legal()

    def test_interval_longer_than_default_timeout_is_rejected(self):
        instance = Instance(
            ip="127.0.0.1", port=8848,
            metadata={"preserved.heart.beat.interval": "20000"},
        )
        self.assertEqual(instance.get_instance_heart_beat_timeout(), 15000)
        with self.assertRaises(NacosException):
            instance.check_instance_is_legal()

    def test_valid_heart_beat_config_is_accepted(self):
        instance = Instance(
            ip="127.0.0.1", port=8848,
            metadata={
                "preserved.heart.beat.interval": "1000",
                "preserved.heart.beat.timeout": "3000",
            },
        )
        self.assertEqual(instance.get_instance_heart_beat_interval(), 1000)
        self.assertEqual(instance.get_instance_heart_beat_timeout(), 3000)
        instance.check_instance_is_legal()

    def test_defaults_are_accepted(self):
        instance = Instance(ip="127.0.0.1", port=8848)
        self.assertEqual(instance.get_instance_heart_beat_interval(), 5000)
        self.assertEqual(instance.get_instance_heart_beat_timeout(), 15000)
        instance.check_instance_is_legal()


if __name__ == "__main__":
    unittest.main()
