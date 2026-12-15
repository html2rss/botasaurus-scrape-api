import unittest

from app.config import Settings
from app.engine.engines import BotasaurusEngine, get_engine, resolve_engine_name
from app.engine.warm_pool import DriverFingerprint
from app.schemas.enums import EngineName
from tests.support.factories import scrape_request


class EngineSeamTests(unittest.TestCase):
    def test_default_engine_resolves_to_botasaurus(self) -> None:
        name = resolve_engine_name(Settings())
        self.assertEqual(name, EngineName.BOTASAURUS)
        self.assertIsInstance(get_engine(name), BotasaurusEngine)

    def test_fingerprint_carries_engine(self) -> None:
        fp = DriverFingerprint.from_request(
            scrape_request(execution_mode="browser"), EngineName.BOTASAURUS
        )
        self.assertEqual(fp.engine, EngineName.BOTASAURUS)


if __name__ == "__main__":
    unittest.main()
