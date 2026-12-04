"""检查结果标签必须反映真实新旧，而不是「拿到清单就算有新版」。"""

from types import SimpleNamespace

import sf_update_flow
from sf_constants import APP_VERSION
from tests._base import SFCase


def _peek(host, name):
    """读替身宿主上的诊断状态：集中在一处，便于审查。"""
    return getattr(host, name)


class CheckOutcomeLabelTests(SFCase):
    def test_labels(self):
        same = SimpleNamespace(version=APP_VERSION)
        newer = SimpleNamespace(version="99.0.0")
        older = SimpleNamespace(version="0.0.1")
        self.assertEqual(sf_update_flow.check_outcome(None, RuntimeError("x")), "error")
        self.assertEqual(sf_update_flow.check_outcome(None, None), "latest")
        self.assertEqual(sf_update_flow.check_outcome(same, None), "latest")
        self.assertEqual(sf_update_flow.check_outcome(newer, None), "new")
        self.assertEqual(sf_update_flow.check_outcome(older, None), "latest")

    def test_sequenced_manifest_follows_the_update_policy(self):
        # 有发布序号时与 sf_update_policy 同一口径：只有 UP_TO_DATE 才算已是最新
        from sf_constants import RELEASE_SEQUENCE
        same = SimpleNamespace(version=APP_VERSION, release_sequence=RELEASE_SEQUENCE)
        replace = SimpleNamespace(version="99.0.0", release_sequence=RELEASE_SEQUENCE)
        rollback = SimpleNamespace(version="0.0.1", release_sequence=RELEASE_SEQUENCE - 1)
        ahead = SimpleNamespace(version="99.0.0", release_sequence=RELEASE_SEQUENCE + 1)
        self.assertEqual(sf_update_flow.check_outcome(same, None), "latest")
        self.assertEqual(sf_update_flow.check_outcome(replace, None), "new")
        self.assertEqual(sf_update_flow.check_outcome(rollback, None), "new")
        self.assertEqual(sf_update_flow.check_outcome(ahead, None), "new")

    def test_unparseable_version_keeps_the_old_label(self):
        # 版本号无法比较时沿用改前的 new，不把「判断不了」记成「已是最新」
        self.assertEqual(sf_update_flow.check_outcome(SimpleNamespace(version="bad"), None), "new")

    def test_record_checked_writes_latest_for_same_version(self):
        logs = []
        flow = sf_update_flow.UpdateFlowController(
            lambda _: None, lambda msg, *a: logs.append(msg), lambda *a: None)
        host = SimpleNamespace(_update_last_check_at=0.0, _quitting=True)
        flow.record_checked(host, False, SimpleNamespace(version=APP_VERSION, stage=""), None)
        self.assertIn("result=latest", logs[0])
        self.assertEqual(_peek(host, "_update_last_result")["outcome"], "latest")
