"""两人访谈「元数据 + 角色」推测命名通路回归测试。

轴表来自卡面「不变式轴表」，真实夹具来自 twitter 任务 2115809881399922849
（见 tests/fixtures/twitter_collison_2115809881399922849/README.md）。
本文件是本卡新增测试的唯一落点，超限老文件只做机械改动。
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from video_transcript_api.llm.core.speaker_duo_inference import (
    DUO_EVIDENCE_TIER,
    select_primary_speakers,
)
from video_transcript_api.llm.core.speaker_inferencer import SpeakerInferencer
from video_transcript_api.llm.prompts.schemas.speaker_mapping import (
    SPEAKER_MAPPING_SCHEMA,
    SPEAKER_ROLE_TYPES,
)

FIXTURE_DIR = (
    Path(__file__).parent.parent
    / "fixtures"
    / "twitter_collison_2115809881399922849"
)

# 轴表第一行的期望显示名（真实夹具）。
EXPECTED_HOST_NAME = "说话人1｜作者关联推测:John Collison"
EXPECTED_GUEST_NAME = "说话人2｜标题关联推测:sama"


def _load_fixture():
    """真实 FunASR 转录 + 任务元数据（标题/作者/描述）。"""
    transcript = json.loads(
        (FIXTURE_DIR / "transcript_funasr.json").read_text(encoding="utf-8")
    )
    metadata = json.loads((FIXTURE_DIR / "metadata.json").read_text(encoding="utf-8"))
    dialogs = [
        {
            "speaker": segment.get("speaker") or "",
            "text": segment.get("text") or "",
            "start_time": segment.get("start_time"),
        }
        for segment in transcript["segments"]
    ]
    return dialogs, metadata


def _make_inferencer():
    llm_client = MagicMock()
    cache_manager = MagicMock()
    cache_manager.get_speaker_mapping.return_value = None
    return SpeakerInferencer(
        llm_client=llm_client,
        cache_manager=cache_manager,
        model="test-model",
        reasoning_effort="low",
    )


def _install_llm(inferencer, structured_output):
    """只打桩 llm_client.call（首轮说话人推断是唯一被调用的任务）。"""
    response = MagicMock()
    response.structured_output = structured_output
    inferencer.llm_client.call = MagicMock(return_value=response)


def _structured_output(candidates, roles=None, mapping=None, confidence=None):
    """构造符合新 SPEAKER_MAPPING_SCHEMA 必填字段形状的首轮输出。"""
    payload = {
        "speaker_mapping": mapping or {speaker: speaker for speaker in candidates},
        "confidence": confidence or {speaker: 0.3 for speaker in candidates},
        "candidates": candidates,
        "roles": {} if roles is None else roles,
        "reasoning": "mock",
    }
    assert set(payload) == set(SPEAKER_MAPPING_SCHEMA["required"])
    return payload


def _candidate(name, evidence_type, quote):
    return {"name": name, "evidence_type": evidence_type, "evidence_quote": quote}


def _dialogs(counts):
    """按每人条数造对话。"""
    dialogs = []
    for speaker, count in counts.items():
        for index in range(count):
            dialogs.append(
                {
                    "speaker": speaker,
                    "text": f"{speaker} says line {index}",
                    "start_time": float(index),
                }
            )
    return dialogs


def _addressed_dialogs(address_line, count=10):
    """两人对话；Speaker1 首次出场前的最后一句是别人对它的称呼。

    称呼句紧贴 Speaker1 的首次出场（context_before 只取出场前最近 2 条），
    这样 dialog_address 证据能逐字核对通过，无需触发自我介绍复核调用。
    """
    dialogs = [
        {
            "speaker": "Speaker2",
            "text": f"Speaker2 says line {index}",
            "start_time": float(index),
        }
        for index in range(count)
    ]
    dialogs[-1]["text"] = address_line
    dialogs += [
        {
            "speaker": "Speaker1",
            "text": f"Speaker1 says line {index}",
            "start_time": float(count + index),
        }
        for index in range(count)
    ]
    return dialogs


class TestDuoPrimarySelection(unittest.TestCase):
    """主要说话人判定：按 base dialogs 的发言条数算占比。"""

    def test_primary_selection_cases(self):
        cases = [
            # (说明, 每人条数, 期望的主要说话人)
            ("两人各半", {"Speaker1": 10, "Speaker2": 10}, ["Speaker1", "Speaker2"]),
            ("三人分摊", {"S1": 10, "S2": 10, "S3": 10}, []),
            ("两个主要 + 3% 小簇", {"S1": 48, "S2": 47, "S3": 3}, ["S1", "S2"]),
            ("两人合计不足 80%", {"S1": 20, "S2": 20, "S3": 60}, []),
        ]
        for label, counts, expected in cases:
            with self.subTest(label):
                speakers = list(counts)
                self.assertEqual(
                    select_primary_speakers(_dialogs(counts), speakers), expected
                )


class TestDuoAxes(unittest.TestCase):
    """轴表各格：结构前提由程序核对，LLM 只给角色与候选。"""

    def _run(self, dialogs, title, author, candidates, roles, speakers=None):
        speakers = speakers or ["Speaker1", "Speaker2"]
        inferencer = _make_inferencer()
        _install_llm(inferencer, _structured_output(candidates, roles=roles))
        result = inferencer.infer(
            speakers=speakers, dialogs=dialogs, title=title, author=author
        )
        return inferencer, result

    def _collison_candidates(self):
        return {
            "Speaker1": [_candidate("John Collison", "author_host", "John Collison")],
            "Speaker2": [_candidate("sama", "title_credit", "@sama")],
        }

    def test_closed_pathway_cases(self):
        """通路必须关闭的各格：两位说话人都保持占位符与原拒绝原因。"""
        dialogs, metadata = _load_fixture()
        collison = self._collison_candidates()
        cases = [
            (
                "角色 unknown",
                dialogs,
                metadata["title"],
                metadata["author"],
                collison,
                {"Speaker1": "host", "Speaker2": "unknown"},
            ),
            (
                "角色重复",
                dialogs,
                metadata["title"],
                metadata["author"],
                collison,
                {"Speaker1": "host", "Speaker2": "host"},
            ),
            (
                "标题两个 @ 提及",
                dialogs,
                "OpenAI’s @sama and @karpathy joined me at the pub",
                metadata["author"],
                collison,
                {"Speaker1": "host", "Speaker2": "guest"},
            ),
            (
                "两人静态候选同名",
                _dialogs({"Speaker1": 10, "Speaker2": 10}),
                "Alex and alex talk",
                "Alex",
                {
                    "Speaker1": [_candidate("Alex", "author_host", "Alex")],
                    "Speaker2": [_candidate("alex", "title_credit", "Alex")],
                },
                {"Speaker1": "host", "Speaker2": "guest"},
            ),
            (
                "一人挂两个不同静态名",
                _dialogs({"Speaker1": 10, "Speaker2": 10}),
                "Johnny and sama joined me at the pub",
                "John",
                {
                    "Speaker1": [
                        _candidate("John", "author_host", "John"),
                        _candidate("Johnny", "title_credit", "Johnny"),
                    ],
                    "Speaker2": [_candidate("sama", "title_credit", "sama")],
                },
                {"Speaker1": "host", "Speaker2": "guest"},
            ),
        ]
        for label, case_dialogs, title, author, candidates, roles in cases:
            with self.subTest(label):
                _, result = self._run(
                    case_dialogs, title, author, candidates, roles
                )
                self.assertEqual(result["mapping"]["Speaker1"], "说话人1")
                self.assertEqual(result["mapping"]["Speaker2"], "说话人2")
                for speaker in ("Speaker1", "Speaker2"):
                    self.assertFalse(result["meta"][speaker]["applied"])
                    self.assertNotIn(DUO_EVIDENCE_TIER, result["meta"][speaker])

    def test_missing_roles_field_closes_pathway(self):
        """轴表第九行：LLM 没给 roles 字段时通路关闭，不报错。"""
        dialogs, metadata = _load_fixture()
        inferencer = _make_inferencer()
        payload = _structured_output(self._collison_candidates())
        del payload["roles"]
        _install_llm(inferencer, payload)
        result = inferencer.infer(
            speakers=["Speaker1", "Speaker2"],
            dialogs=dialogs,
            title=metadata["title"],
            author=metadata["author"],
        )
        self.assertEqual(result["mapping"]["Speaker1"], "说话人1")
        self.assertEqual(result["mapping"]["Speaker2"], "说话人2")
        self.assertNotIn(DUO_EVIDENCE_TIER, result["meta"]["Speaker1"])

    def test_small_cluster_keeps_placeholder(self):
        """轴表第五行：小簇保持占位符，两个主要说话人照样采用。"""
        dialogs = _dialogs({"Speaker1": 48, "Speaker2": 47, "Speaker3": 3})
        candidates = {
            "Speaker1": [_candidate("Ann", "author_host", "Ann")],
            "Speaker2": [_candidate("Bob", "title_credit", "Bob")],
            "Speaker3": [],
        }
        _, result = self._run(
            dialogs,
            "Ann and Bob talk",
            "Ann",
            candidates,
            {"Speaker1": "host", "Speaker2": "guest"},
            speakers=["Speaker1", "Speaker2", "Speaker3"],
        )
        self.assertEqual(result["mapping"]["Speaker1"], "说话人1｜作者关联推测:Ann")
        self.assertEqual(result["mapping"]["Speaker2"], "说话人2｜标题关联推测:Bob")
        self.assertEqual(result["mapping"]["Speaker3"], "说话人3")
        self.assertFalse(result["meta"]["Speaker3"]["applied"])

    def test_adopted_dialog_name_leaves_solo_metadata_for_other_speaker(self):
        """轴表第八行：一人已被对话称呼采用，另一人走单边元数据定名。

        本卡之前的机制是「两位各需一条静态候选」，此场景整条关闭；
        本卡开放单边命名后：Speaker1 的名字来自对话称呼（dialog_address，
        无静态候选），Speaker2 是唯一有核对通过静态候选的一位，照常
        单边定名；只要定出的名字与 Speaker1 已采用的名字（casefold）
        不同就不算撞名（Sam ≠ sama）。
        """
        dialogs = _addressed_dialogs("Sam welcome to the show")
        candidates = {
            "Speaker1": [
                _candidate("Sam", "dialog_address", "Sam welcome to the show")
            ],
            "Speaker2": [_candidate("sama", "title_credit", "sama")],
        }
        _, result = self._run(
            dialogs,
            "sama joined me at the pub",
            "John",
            candidates,
            {"Speaker1": "host", "Speaker2": "guest"},
        )
        # 现行规则已采用的名字保持不变（dialog_address 单证据）。
        self.assertEqual(result["mapping"]["Speaker1"], "Sam")
        self.assertEqual(
            result["mapping"]["Speaker2"], "说话人2｜标题关联推测:sama"
        )
        self.assertTrue(result["meta"]["Speaker2"]["applied"])
        self.assertEqual(result["meta"]["Speaker2"]["evidence_tier"], DUO_EVIDENCE_TIER)

    def test_identical_adopted_name_conflict_closes_pathway(self):
        """已采用的名字与本通路定出的名字 casefold 相等时关闭通路。"""
        dialogs = _addressed_dialogs("Sama welcome to the show")
        candidates = {
            "Speaker1": [
                _candidate("Sama", "dialog_address", "Sama welcome to the show"),
                _candidate("John", "author_host", "John"),
            ],
            "Speaker2": [_candidate("sama", "title_credit", "sama")],
        }
        _, result = self._run(
            dialogs,
            "sama joined me at the pub",
            "John",
            candidates,
            {"Speaker1": "host", "Speaker2": "guest"},
        )
        self.assertTrue(result["meta"]["Speaker1"]["applied"])
        self.assertEqual(result["mapping"]["Speaker2"], "说话人2")
        self.assertFalse(result["meta"]["Speaker2"]["applied"])

    def test_both_candidate_types_pick_by_role(self):
        """同一位说话人两类静态候选都有时：host 优先作者署名，guest 优先标题名。"""
        dialogs = _dialogs({"Speaker1": 10, "Speaker2": 10})
        candidates = {
            "Speaker1": [
                _candidate("Ann", "author_host", "Ann"),
                _candidate("Ann", "title_credit", "Ann"),
            ],
            "Speaker2": [
                _candidate("Bob", "title_credit", "Bob"),
                _candidate("Bob", "author_host", "Bob"),
            ],
        }
        _, result = self._run(
            dialogs,
            "Ann and Bob talk",
            "Ann",
            candidates,
            {"Speaker1": "host", "Speaker2": "guest"},
        )
        self.assertEqual(result["mapping"]["Speaker1"], "说话人1｜作者关联推测:Ann")
        self.assertEqual(result["mapping"]["Speaker2"], "说话人2｜标题关联推测:Bob")

    def test_solo_naming_source_role_mismatch_closes_pathway(self):
        """单边：S1 只有 author_host，role=guest：来源与角色不一致，通路关闭。

        对应生产样本 BV1LYj36MEQW：模型给 S1 绑作者刘钊泽、却把 S1 判为 guest。
        """
        dialogs = _dialogs({"Speaker1": 10, "Speaker2": 10})
        candidates = {
            "Speaker1": [_candidate("刘钊泽", "author_host", "刘钊泽")],
            "Speaker2": [],
        }
        _, result = self._run(
            dialogs,
            "刘钊泽聊了聊律师行业",
            "刘钊泽",
            candidates,
            {"Speaker1": "guest", "Speaker2": "host"},
        )
        self.assertEqual(result["mapping"]["Speaker1"], "说话人1")
        self.assertFalse(result["meta"]["Speaker1"]["applied"])
        self.assertNotIn(DUO_EVIDENCE_TIER, result["meta"]["Speaker1"])

    def test_solo_naming_title_credit_guest_is_adopted(self):
        """单边：S1 只有 title_credit、role=guest：单边定名 medium。

        另一位（无候选、role=host）保持现行占位符。
        """
        dialogs = _dialogs({"Speaker1": 10, "Speaker2": 10})
        candidates = {
            "Speaker1": [_candidate("清月", "title_credit", "清月")],
            "Speaker2": [],
        }
        _, result = self._run(
            dialogs,
            "清月： solo founder 专访",
            "",
            candidates,
            {"Speaker1": "guest", "Speaker2": "host"},
        )
        self.assertEqual(result["mapping"]["Speaker1"], "说话人1｜标题关联推测:清月")
        self.assertEqual(result["mapping"]["Speaker2"], "说话人2")
        self.assertEqual(result["meta"]["Speaker1"]["evidence_tier"], DUO_EVIDENCE_TIER)
        self.assertEqual(result["meta"]["Speaker1"]["role"], "guest")

    def test_solo_naming_both_types_pick_role_consistent(self):
        """单边：两类静态候选都有时，取与角色一致的那类。"""
        dialogs = _dialogs({"Speaker1": 10, "Speaker2": 10})
        candidates = {
            "Speaker1": [
                _candidate("国平", "title_credit", "国平"),
                _candidate("国平", "author_host", "国平"),
            ],
            "Speaker2": [],
        }
        _, result = self._run(
            dialogs,
            "国平聊了聊宏观",
            "国平",
            candidates,
            {"Speaker1": "host", "Speaker2": "guest"},
        )
        self.assertEqual(result["mapping"]["Speaker1"], "说话人1｜作者关联推测:国平")

    def test_solo_naming_second_speaker_with_two_names_still_names_solo(self):
        """单边：另一位挂两个不同静态名，只影响它自己保持占位符；

        solo 一位的定名正确性不依赖另一位的候选，照常单边定名。
        （轴表未覆盖格，按「总能给出最可能的人名」的目标处理，已在报告说明。）
        """
        dialogs = _dialogs({"Speaker1": 10, "Speaker2": 10})
        candidates = {
            "Speaker1": [_candidate("国平", "author_host", "国平")],
            "Speaker2": [
                _candidate("阿哲", "title_credit", "阿哲"),
                _candidate("阿泽", "title_credit", "阿泽"),
            ],
        }
        _, result = self._run(
            dialogs,
            "国平聊了聊宏观",
            "国平",
            candidates,
            {"Speaker1": "host", "Speaker2": "guest"},
        )
        self.assertEqual(result["mapping"]["Speaker1"], "说话人1｜作者关联推测:国平")
        self.assertEqual(result["mapping"]["Speaker2"], "说话人2")
        self.assertNotIn(DUO_EVIDENCE_TIER, result["meta"]["Speaker2"])

    def test_solo_naming_adopted_name_conflict_closes_pathway(self):
        """单边撞名：solo 的名字与另一位已采用的名字 casefold 相等时关闭。"""
        dialogs = _addressed_dialogs("Sama welcome to the show")
        candidates = {
            "Speaker1": [
                _candidate("Sama", "dialog_address", "Sama welcome to the show")
            ],
            "Speaker2": [_candidate("sama", "title_credit", "sama")],
        }
        _, result = self._run(
            dialogs,
            "sama joined me at the pub",
            "John",
            candidates,
            {"Speaker1": "host", "Speaker2": "guest"},
        )
        self.assertEqual(result["mapping"]["Speaker1"], "Sama")
        self.assertEqual(result["mapping"]["Speaker2"], "说话人2")
        self.assertFalse(result["meta"]["Speaker2"]["applied"])

    def test_solo_naming_account_title_with_extra_mention_closes_pathway(self):
        """单边账号型标题名：标题还 @ 了别人时无法确认谁是嘉宾，通路关闭。"""
        dialogs = _dialogs({"Speaker1": 10, "Speaker2": 10})
        candidates = {
            "Speaker1": [],
            "Speaker2": [_candidate("alice", "title_credit", "@alice")],
        }
        _, result = self._run(
            dialogs,
            "@alice and @bob talk",
            "Bob",
            candidates,
            {"Speaker1": "host", "Speaker2": "guest"},
        )
        self.assertEqual(result["mapping"]["Speaker2"], "说话人2")
        self.assertFalse(result["meta"]["Speaker2"]["applied"])

    def test_fullname_title_credit_ignores_at_mentions(self):
        """@ 规则收窄：名字来自标题正文全名时不受 @ 计数影响（生产样本
        2110818209989558508：标题里第二个 @ 是公司账号，不应整条关闭）。"""
        dialogs = _dialogs({"Speaker1": 10, "Speaker2": 10})
        candidates = {
            "Speaker1": [
                _candidate("Sabrina Halper", "author_host", "Sabrina Halper")
            ],
            "Speaker2": [
                _candidate(
                    "Ali Ansari",
                    "title_credit",
                    "Ali Ansari (@aliansarinik), the 25-year-old solo founder and CEO of @micro1_ai",
                )
            ],
        }
        _, result = self._run(
            dialogs,
            "I sat down with Ali Ansari (@aliansarinik), the 25-year-old solo founder "
            "and CEO of @micro1_ai, on building fast",
            "Sabrina Halper",
            candidates,
            {"Speaker1": "host", "Speaker2": "guest"},
        )
        self.assertEqual(
            result["mapping"]["Speaker1"], "说话人1｜作者关联推测:Sabrina Halper"
        )
        self.assertEqual(
            result["mapping"]["Speaker2"], "说话人2｜标题关联推测:Ali Ansari"
        )
        self.assertEqual(result["meta"]["Speaker1"]["evidence_tier"], DUO_EVIDENCE_TIER)
        self.assertEqual(result["meta"]["Speaker2"]["evidence_tier"], DUO_EVIDENCE_TIER)

    def test_account_title_with_extra_mention_still_closes_pathway(self):
        """@ 规则收窄后仍关：账号型名字 + 标题里其余 @ 提及 ≥ 1。"""
        dialogs = _dialogs({"Speaker1": 10, "Speaker2": 10})
        candidates = {
            "Speaker1": [_candidate("Bob", "author_host", "Bob")],
            "Speaker2": [_candidate("alice", "title_credit", "@alice")],
        }
        _, result = self._run(
            dialogs,
            "@alice and @bob talk",
            "Bob",
            candidates,
            {"Speaker1": "host", "Speaker2": "guest"},
        )
        self.assertEqual(result["mapping"]["Speaker1"], "说话人1")
        self.assertEqual(result["mapping"]["Speaker2"], "说话人2")

    def test_role_only_applies_to_rejected_speaker(self):
        """现行规则已定名的人保持现行结果，本通路不插手。"""
        dialogs = _addressed_dialogs("Ann welcome to the show")
        candidates = {
            "Speaker1": [
                _candidate("Ann", "dialog_address", "Ann welcome to the show"),
                _candidate("John", "author_host", "John"),
            ],
            "Speaker2": [_candidate("Bob", "title_credit", "Bob")],
        }
        _, result = self._run(
            dialogs,
            "Bob joined me at the pub",
            "John",
            candidates,
            {"Speaker1": "host", "Speaker2": "guest"},
        )
        self.assertEqual(
            result["mapping"]["Speaker1"], "说话人1｜作者关联推测:John｜对话称:Ann"
        )
        self.assertEqual(result["mapping"]["Speaker2"], "说话人2｜标题关联推测:Bob")
        self.assertTrue(result["meta"]["Speaker2"]["applied"])
        self.assertEqual(result["meta"]["Speaker2"]["evidence_tier"], DUO_EVIDENCE_TIER)
        self.assertEqual(result["meta"]["Speaker2"]["role"], "guest")
        # 已被现行规则采用的人不带 duo tier。
        self.assertNotIn("evidence_tier", result["meta"]["Speaker1"])


class TestSoloHostPathway(unittest.TestCase):
    """v9 单主播主导通路（solo_host_metadata）：唯一主导 + host + 唯一静态候选。"""

    def test_solo_host_adopted_as_medium(self):
        """正例：S1 占比 ≥45% 且 ≥2x 第二名、role=host、唯一 author_host 候选
        → 采用「说话人1｜作者关联推测:Ann」，medium 档。"""
        dialogs = _dialogs({"Speaker1": 60, "Speaker2": 5, "Speaker3": 3})
        candidates = {
            "Speaker1": [_candidate("Ann", "author_host", "Ann")],
            "Speaker2": [],
            "Speaker3": [],
        }
        _, result = self._run(dialogs, candidates, roles={"Speaker1": "host"})
        self.assertEqual(result["mapping"]["Speaker1"], "说话人1｜作者关联推测:Ann")
        self.assertTrue(result["meta"]["Speaker1"]["applied"])
        self.assertEqual(result["meta"]["Speaker1"]["evidence_tier"], "solo_host_metadata")
        self.assertEqual(result["meta"]["Speaker1"]["role"], "host")
        self.assertNotIn("rejection_reason", result["meta"]["Speaker1"])
        entry = result["meta"]["Speaker1"]
        self.assertEqual(entry["confidence_level"], "medium")
        self.assertEqual(entry["guess_name"], "Ann")

    def test_solo_host_title_credit_variant(self):
        """title_credit 来源同样采用，marker 用「标题关联推测」。"""
        dialogs = _dialogs({"Speaker1": 60, "Speaker2": 5, "Speaker3": 3})
        candidates = {"Speaker1": [_candidate("清月", "title_credit", "清月")]}
        _, result = self._run(
            dialogs, candidates, roles={"Speaker1": "host"}, title="清月的深夜节目"
        )
        self.assertEqual(result["mapping"]["Speaker1"], "说话人1｜标题关联推测:清月")
        self.assertEqual(result["meta"]["Speaker1"]["evidence_tier"], "solo_host_metadata")

    def test_solo_host_closes_on_non_host_role(self):
        """role != host：通路关闭。"""
        dialogs = _dialogs({"Speaker1": 60, "Speaker2": 5, "Speaker3": 3})
        candidates = {"Speaker1": [_candidate("Ann", "author_host", "Ann")]}
        _, result = self._run(dialogs, candidates, roles={"Speaker1": "guest"})
        self.assertEqual(result["mapping"]["Speaker1"], "说话人1")
        self.assertNotIn("evidence_tier", result["meta"]["Speaker1"])

    def test_solo_host_closes_on_missing_roles(self):
        """LLM 未给 roles：通路关闭。"""
        dialogs = _dialogs({"Speaker1": 60, "Speaker2": 5, "Speaker3": 3})
        candidates = {"Speaker1": [_candidate("Ann", "author_host", "Ann")]}
        _, result = self._run(dialogs, candidates, roles=None)
        self.assertEqual(result["mapping"]["Speaker1"], "说话人1")

    def test_solo_host_closes_when_share_not_dominant(self):
        """占比不足（S1 30 条 vs S2 16 条：30 < 2*16）：通路关闭。"""
        dialogs = _dialogs({"Speaker1": 30, "Speaker2": 16, "Speaker3": 2})
        candidates = {"Speaker1": [_candidate("Ann", "author_host", "Ann")]}
        _, result = self._run(dialogs, candidates, roles={"Speaker1": "host"})
        self.assertEqual(result["mapping"]["Speaker1"], "说话人1")
        self.assertNotIn("evidence_tier", result["meta"]["Speaker1"])

    def test_solo_host_closes_on_multiple_candidates(self):
        """静态候选名 casefold 去重后 ≠1：通路关闭。"""
        dialogs = _dialogs({"Speaker1": 60, "Speaker2": 5, "Speaker3": 3})
        candidates = {
            "Speaker1": [
                _candidate("Ann", "author_host", "Ann"),
                _candidate("Anna", "title_credit", "Anna"),
            ]
        }
        _, result = self._run(
            dialogs, candidates, roles={"Speaker1": "host"}, title="Anna and Ann 节目"
        )
        self.assertEqual(result["mapping"]["Speaker1"], "说话人1")

    def test_solo_host_closes_on_account_with_extra_mention(self):
        """账号型标题名 + 标题里还有其他 @ 提及：通路关闭。"""
        dialogs = _dialogs({"Speaker1": 60, "Speaker2": 5, "Speaker3": 3})
        candidates = {"Speaker1": [_candidate("alice", "title_credit", "@alice")]}
        _, result = self._run(
            dialogs, candidates, roles={"Speaker1": "host"}, title="@alice and @bob talk"
        )
        self.assertEqual(result["mapping"]["Speaker1"], "说话人1")

    def test_solo_host_closes_on_adopted_name_conflict(self):
        """与另一已采用说话人撞名（casefold）：通路关闭。

        少数派 Speaker2 先经全量回查被「Ann」对话称呼采用（high）；主导者
        Speaker1 的 author_host 候选同名 → solo 通路关闭。
        """
        dialogs = [
            {"speaker": "Speaker2", "text": "大家好，我是今天的嘉宾。", "start_time": 0.0},
            {"speaker": "Speaker1", "text": "Ann，你来说说这个话题。", "start_time": 1.0},
            {"speaker": "Speaker2", "text": "好的，我来说。", "start_time": 2.0},
        ] + [
            {"speaker": "Speaker1", "text": f"host continues {index}", "start_time": 3.0 + index}
            for index in range(40)
        ]
        candidates = {
            "Speaker1": [_candidate("Ann", "author_host", "Ann")],
            "Speaker2": [_candidate("Ann", "dialog_address", "Ann，你来说说这个话题。")],
        }
        _, result = self._run(
            dialogs, candidates, roles={"Speaker1": "host"},
        )
        self.assertEqual(result["mapping"]["Speaker2"], "Ann")
        self.assertTrue(result["meta"]["Speaker2"]["applied"])
        self.assertEqual(result["mapping"]["Speaker1"], "说话人1")
        self.assertNotIn("evidence_tier", result["meta"]["Speaker1"])

    def _run(self, dialogs, candidates, roles, title="清月的单人主持节目", speakers=None):
        speakers = speakers or list(candidates)
        inferencer = _make_inferencer()
        _install_llm(inferencer, _structured_output(candidates, roles=roles))
        result = inferencer.infer(
            speakers=speakers, dialogs=dialogs, title=title, author="Ann"
        )
        return inferencer, result

    def _levels(self, result, speaker):
        entry = result["meta"][speaker]
        return entry.get("confidence_level"), entry.get("guess_name")


class TestDuoRosterExclusionPathway(unittest.TestCase):
    """v9 双人简介名单排除法（duo_roster_exclusion）。"""

    def _roster_dialogs(self):
        """两个对等主要说话人；S1 将被对话称呼采用为 Ann。"""
        dialogs = []
        for index in range(10):
            dialogs.append({"speaker": "S2", "text": f"S2 line {index}", "start_time": float(index)})
        dialogs[-1]["text"] = "Ann welcome to the show"
        dialogs += [
            {"speaker": "S1", "text": f"S1 line {index}", "start_time": float(10 + index)}
            for index in range(10)
        ]
        return dialogs

    def test_roster_exclusion_adopted_as_medium(self):
        """正例：S1 已 high 采用 Ann；简介名单核对通过的名字去重后恰好
        {Ann, Bob}，Ann 锚定已采用者 → 剩余 Bob 归 S2，medium 档。"""
        dialogs = self._roster_dialogs()
        candidates = {
            "S1": [
                _candidate("Ann", "dialog_address", "Ann welcome to the show"),
                _candidate("Ann", "description_roster", "Ann"),
            ],
            "S2": [_candidate("Bob", "description_roster", "Bob")],
        }
        inferencer = _make_inferencer()
        _install_llm(
            inferencer,
            _structured_output(candidates, roles={"S1": "host", "S2": "guest"}),
        )
        result = inferencer.infer(
            speakers=["S1", "S2"], dialogs=dialogs,
            title="Ann and Bob talk", description="with Ann and Bob",
        )
        self.assertEqual(result["mapping"]["S1"], "Ann")
        self.assertEqual(result["mapping"]["S2"], "说话人2｜简介关联推测:Bob")
        self.assertTrue(result["meta"]["S2"]["applied"])
        self.assertEqual(result["meta"]["S2"]["evidence_tier"], "duo_roster_exclusion")
        level, guess, basis = (
            result["meta"]["S2"].get("confidence_level"),
            result["meta"]["S2"].get("guess_name"),
            result["meta"]["S2"].get("basis"),
        )
        self.assertEqual(level, "medium")
        self.assertEqual(guess, "Bob")
        self.assertEqual(basis["evidence_type"], "description_roster")
        self.assertIsNone(basis["role"])

    def test_roster_closes_when_roster_names_not_two(self):
        """全任务 roster 名去重后 ≠2：通路关闭。"""
        dialogs = self._roster_dialogs()
        candidates = {
            "S1": [
                _candidate("Ann", "dialog_address", "Ann welcome to the show"),
                _candidate("Ann", "description_roster", "Ann"),
            ],
            "S2": [
                _candidate("Bob", "description_roster", "Bob"),
                _candidate("Cate", "description_roster", "Cate"),
            ],
        }
        inferencer = _make_inferencer()
        _install_llm(
            inferencer,
            _structured_output(candidates, roles={"S1": "host", "S2": "guest"}),
        )
        result = inferencer.infer(
            speakers=["S1", "S2"], dialogs=dialogs,
            title="Ann and Bob talk", description="with Ann, Bob and Cate",
        )
        self.assertEqual(result["mapping"]["S2"], "说话人2")
        self.assertNotIn("evidence_tier", result["meta"]["S2"])

    def test_roster_closes_when_anchor_does_not_match_adopted(self):
        """roster 第二个名字来自第三人候选、锚不到已采用者：通路关闭。"""
        dialogs = self._roster_dialogs() + [
            {"speaker": "S3", "text": "S3 line", "start_time": 100.0},
        ]
        candidates = {
            "S1": [_candidate("Ann", "dialog_address", "Ann welcome to the show")],
            "S2": [_candidate("Bob", "description_roster", "Bob")],
            "S3": [_candidate("Zoe", "description_roster", "Zoe")],
        }
        inferencer = _make_inferencer()
        _install_llm(
            inferencer,
            _structured_output(candidates, roles={"S1": "host", "S2": "guest"}),
        )
        result = inferencer.infer(
            speakers=["S1", "S2", "S3"], dialogs=dialogs,
            title="Ann and Bob talk", description="with Zoe and Bob",
        )
        self.assertEqual(result["mapping"]["S2"], "说话人2")
        self.assertNotIn("evidence_tier", result["meta"]["S2"])

    def test_roster_closes_when_target_has_multiple_roster_names(self):
        """未定名者名下 roster 候选去重后 ≠1：通路关闭。"""
        dialogs = self._roster_dialogs()
        candidates = {
            "S1": [
                _candidate("Ann", "dialog_address", "Ann welcome to the show"),
                _candidate("Ann", "description_roster", "Ann"),
            ],
            "S2": [
                _candidate("Bob", "description_roster", "Bob"),
                _candidate("Bobby", "description_roster", "Bobby"),
            ],
        }
        inferencer = _make_inferencer()
        _install_llm(
            inferencer,
            _structured_output(candidates, roles={"S1": "host", "S2": "guest"}),
        )
        result = inferencer.infer(
            speakers=["S1", "S2"], dialogs=dialogs,
            title="Ann and Bob talk", description="with Ann, Bob and Bobby",
        )
        self.assertEqual(result["mapping"]["S2"], "说话人2")
        self.assertNotIn("evidence_tier", result["meta"]["S2"])


class TestNameConflictGuard(unittest.TestCase):
    """v9 同视频撞名保护统一收口（所有通路结束后）。"""

    def _same_name_dialogs(self):
        """两个说话人的采样区里都有对彼此的「老王」称呼（各自 verified）。"""
        return [
            {"speaker": "Speaker1", "text": "老王，请你先说。", "start_time": 0.0},
            {"speaker": "Speaker2", "text": "老王，谢谢邀请，我开始。", "start_time": 1.0},
            {"speaker": "Speaker1", "text": "好，继续。", "start_time": 2.0},
            {"speaker": "Speaker2", "text": "继续。", "start_time": 3.0},
        ]

    def test_same_tier_high_conflict_reverts_both(self):
        """两个 high（dialog_address）同名：同级冲突双方回退占位符，
        guess_name 保留 low 档推测名，meta 记 name_conflict_deduplicated。"""
        dialogs = self._same_name_dialogs()
        candidates = {
            "Speaker1": [_candidate("老王", "dialog_address", "老王，谢谢邀请，我开始。")],
            "Speaker2": [_candidate("老王", "dialog_address", "老王，请你先说。")],
        }
        inferencer = _make_inferencer()
        _install_llm(
            inferencer,
            _structured_output(
                candidates, mapping={"Speaker1": "老王", "Speaker2": "老王"}
            ),
        )
        result = inferencer.infer(speakers=["Speaker1", "Speaker2"], dialogs=dialogs, title="t")
        for speaker, number in (("Speaker1", 1), ("Speaker2", 2)):
            entry = result["meta"][speaker]
            self.assertEqual(result["mapping"][speaker], f"说话人{number}")
            self.assertFalse(entry["applied"])
            self.assertEqual(entry["rejection_reason"], "name_conflict_deduplicated")
            self.assertEqual(entry["confidence_level"], "low")
            self.assertEqual(entry["guess_name"], "老王")

    def test_high_kept_medium_reverted(self):
        """high 与 medium 同名：medium（solo_host 通路形态）回退，high 保留。

        单元级直接构造 guard 输入：端到端上各推测通路内部已自带撞名检查
        （先整条关闭），guard 是统一收口的最后一道防线。
        """
        from video_transcript_api.llm.core.speaker_naming_rules import (
            apply_name_conflict_guard,
        )

        result = {
            "mapping": {
                "Speaker1": "Sam",
                "Speaker2": "说话人2｜作者关联推测:sam",
            },
            "meta": {
                "Speaker1": {
                    "name": "Sam", "confidence": 0.9, "applied": True, "sampled": True,
                    "candidates": [], "verified_candidates": [
                        _candidate("Sam", "dialog_address", "Sam welcome"),
                    ],
                },
                "Speaker2": {
                    "name": "sam", "confidence": 0.3, "applied": True, "sampled": True,
                    "evidence_tier": "solo_host_metadata", "role": "host",
                    "candidates": [], "verified_candidates": [
                        _candidate("sam", "author_host", "sam"),
                    ],
                },
            },
            "low_confidence": [],
        }
        guarded = apply_name_conflict_guard(result)
        self.assertEqual(guarded["mapping"]["Speaker1"], "Sam")
        self.assertTrue(guarded["meta"]["Speaker1"]["applied"])
        self.assertEqual(guarded["mapping"]["Speaker2"], "说话人2")
        self.assertFalse(guarded["meta"]["Speaker2"]["applied"])
        self.assertEqual(
            guarded["meta"]["Speaker2"]["rejection_reason"], "name_conflict_deduplicated"
        )

    def test_guard_is_order_independent(self):
        """同级冲突回退与遍历顺序无关：说话人列表逆序输入结果对称一致。"""
        dialogs = self._same_name_dialogs()
        results = []
        for speakers in (["Speaker1", "Speaker2"], ["Speaker2", "Speaker1"]):
            inferencer = _make_inferencer()
            candidates = {
                "Speaker1": [_candidate("老王", "dialog_address", "老王，谢谢邀请，我开始。")],
                "Speaker2": [_candidate("老王", "dialog_address", "老王，请你先说。")],
            }
            _install_llm(
                inferencer,
                _structured_output(
                    candidates, mapping={"Speaker1": "老王", "Speaker2": "老王"}
                ),
            )
            results.append(
                inferencer.infer(speakers=speakers, dialogs=dialogs, title="t")["mapping"]
            )
        self.assertEqual(results[0]["Speaker1"], results[1]["Speaker1"])
        self.assertEqual(results[0]["Speaker2"], results[1]["Speaker2"])
        self.assertEqual(results[0]["Speaker1"], "说话人1")
        self.assertEqual(results[0]["Speaker2"], "说话人2")


class TestCollisonFixtureEndToEnd(unittest.TestCase):
    """真实夹具 + 只打桩 llm_client.call：从 infer() 入口到渲染产物。"""

    def setUp(self):
        self.dialogs, self.metadata = _load_fixture()
        self.candidates = {
            "Speaker1": [_candidate("John Collison", "author_host", "John Collison")],
            "Speaker2": [_candidate("sama", "title_credit", "@sama")],
        }
        self.inferencer = _make_inferencer()
        _install_llm(
            self.inferencer,
            _structured_output(
                self.candidates,
                roles={"Speaker1": "host", "Speaker2": "guest"},
                mapping={"Speaker1": "John Collison", "Speaker2": "sama"},
            ),
        )
        self.result = self.inferencer.infer(
            speakers=["Speaker1", "Speaker2"],
            dialogs=self.dialogs,
            title=self.metadata["title"],
            author=self.metadata["author"],
            description=self.metadata["description"],
        )

    def test_mapping_equals_axis_row(self):
        """轴表第一行：两位主要说话人都拿到带推测标注的名字。"""
        self.assertEqual(
            self.result["mapping"],
            {"Speaker1": EXPECTED_HOST_NAME, "Speaker2": EXPECTED_GUEST_NAME},
        )
        self.assertEqual(self.result["low_confidence"], [])

    def test_meta_records_tier_and_role(self):
        for speaker, role in (("Speaker1", "host"), ("Speaker2", "guest")):
            entry = self.result["meta"][speaker]
            self.assertTrue(entry["applied"])
            self.assertEqual(entry["evidence_tier"], DUO_EVIDENCE_TIER)
            self.assertEqual(entry["role"], role)
            self.assertNotIn("rejection_reason", entry)
            self.assertTrue(entry["verified_candidates"])

    def test_only_one_llm_call_and_schema_shape(self):
        """LLM 输出是跨进程边界：mock 形状必须符合新 schema。"""
        self.assertEqual(self.inferencer.llm_client.call.call_count, 1)
        call = self.inferencer.llm_client.call.call_args
        self.assertEqual(call.kwargs["task_type"], "speaker_inference")
        self.assertEqual(call.kwargs["response_schema"], SPEAKER_MAPPING_SCHEMA)
        schema = call.kwargs["response_schema"]
        self.assertIn("roles", schema["required"])
        self.assertEqual(
            schema["properties"]["roles"]["additionalProperties"]["enum"],
            list(SPEAKER_ROLE_TYPES),
        )

    def test_roles_instruction_reaches_the_llm(self):
        """角色说明必须真的进入本轮 system prompt（roles 与 candidates 同属一次调用）。"""
        system_prompt = self.inferencer.llm_client.call.call_args.kwargs["system_prompt"]
        for fragment in ("roles", "host", "guest", "unknown", "提问", "作者"):
            self.assertIn(fragment, system_prompt)

    def test_rendered_html_has_no_pending_badge(self):
        """渲染后两位说话人都不带「待确认」徽章。"""
        from video_transcript_api.utils.rendering.dialog_renderer import DialogRenderer

        payload = {
            "dialogs": [
                {
                    "segment_id": f"seg-{index}",
                    "speaker": self.result["mapping"][dialog["speaker"]],
                    "speaker_id": dialog["speaker"],
                    "text": dialog["text"],
                    "start_time": "00:00:01",
                }
                for index, dialog in enumerate(self.dialogs[:6])
            ],
            "speaker_mapping": self.result["mapping"],
            "speaker_inference_meta": self.result["meta"],
        }
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "render"
            cache_dir.mkdir()
            (cache_dir / "llm_processed.json").write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
            html_out = DialogRenderer()._render_from_structured_data(str(cache_dir))

        self.assertIn("作者关联推测:John Collison", html_out)
        self.assertIn("标题关联推测:sama", html_out)
        self.assertNotIn('data-speaker-status="pending"', html_out)


class TestDuoSchemaContract(unittest.TestCase):
    """roles 字段的 schema 契约。"""

    def test_roles_is_required(self):
        self.assertIn("roles", SPEAKER_MAPPING_SCHEMA["required"])
        self.assertEqual(
            SPEAKER_MAPPING_SCHEMA["properties"]["roles"]["type"], "object"
        )

    def test_role_domain_is_closed(self):
        enum_values = SPEAKER_MAPPING_SCHEMA["properties"]["roles"][
            "additionalProperties"
        ]["enum"]
        self.assertEqual(tuple(enum_values), SPEAKER_ROLE_TYPES)
        self.assertEqual(set(SPEAKER_ROLE_TYPES), {"host", "guest", "unknown"})
