# test_statusline.py — 実行: python3 -m unittest test_statusline
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import statusline

RESET_AT = 1_800_000_000


class TestParsePlan(unittest.TestCase):
    def _parse(self, acct):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"oauthAccount": acct}, f)
        self.addCleanup(os.unlink, f.name)
        return statusline.parse_plan(f.name)

    def test_planDisplayNameを優先する(self):
        self.assertEqual(self._parse({"planDisplayName": "Ultra",
                                      "organizationRateLimitTier": "default_claude_max_20x"}), "Ultra")

    def test_planDisplayNameが無ければ枠区分から組み立てる(self):
        self.assertEqual(self._parse({"organizationRateLimitTier": "default_claude_max_20x"}), "Max 20x")

    def test_planDisplayNameが空や非文字列なら枠区分に落ちる(self):
        self.assertEqual(self._parse({"planDisplayName": "  ",
                                      "organizationRateLimitTier": "default_claude_max_5x"}), "Max 5x")
        self.assertEqual(self._parse({"planDisplayName": 1,
                                      "organizationRateLimitTier": "default_claude_pro"}), "Pro")

    def test_組織種別にも落ちる(self):
        self.assertEqual(self._parse({"organizationType": "claude_team"}), "Team")


class TestPlanCache(unittest.TestCase):
    def test_旧版のキャッシュは使わない(self):
        with tempfile.TemporaryDirectory() as home:
            src = os.path.join(home, ".claude.json")
            cache = os.path.join(home, "plan.cache")
            with open(src, "w") as f:
                json.dump({"oauthAccount": {"planDisplayName": "Ultra"}}, f)
            with open(cache, "w") as f:  # 版の無い旧形式のキャッシュ
                f.write(f"{int(os.stat(src).st_mtime)}\tMax 20x")
            with mock.patch.object(statusline, "ACCOUNT_JSON", src), \
                 mock.patch.object(statusline, "PLAN_CACHE_PATH", cache):
                self.assertEqual(statusline.plan_name(), "Ultra")


class TestConfigDir(unittest.TestCase):
    """参照先は読み込み時に決まるので、別プロセスで環境変数を変えて確かめる。"""
    def _paths(self, ccd):
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"}
        env["HOME"] = "/home/u"
        if ccd is not None:
            env["CLAUDE_CONFIG_DIR"] = ccd
        code = ("import statusline as s;"
                "print(s.ACCOUNT_JSON, s.PLAN_CACHE_PATH, s.CODEX_CACHE_PATH, s.EFF_CACHE_DIR)")
        return subprocess.run([sys.executable, "-c", code], env=env, text=True, check=True,
                              cwd=os.path.dirname(os.path.abspath(statusline.__file__)),
                              stdout=subprocess.PIPE).stdout.split()

    def test_未設定や空なら従来の場所(self):
        want = ["/home/u/.claude.json", "/home/u/.claude/statusline-plan.cache",
                "/home/u/.claude/statusline-codex.cache", "/home/u/.claude/statusline-eff"]
        self.assertEqual(self._paths(None), want)
        self.assertEqual(self._paths(""), want)

    def test_設定したらすべてその中を見る(self):
        self.assertEqual(self._paths("~/.claude-work"),
                         ["/home/u/.claude-work/" + n for n in
                          (".claude.json", "statusline-plan.cache", "statusline-codex.cache", "statusline-eff")])


class TestRateLimitSections(unittest.TestCase):
    def setUp(self):
        # 実環境の codex セッション・設定・キャッシュを読み書きさせない
        for name, value in (("codex_limits", None), ("format_codex", None),
                            ("format_meta", None), ("format_dir", None)):
            p = mock.patch.object(statusline, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def _render(self, rate_limits):
        data = {} if rate_limits is None else {"rate_limits": rate_limits}
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(data))):
            return statusline.render()

    def test_週枠だけ届いていれば5h枠を出さない(self):
        out = self._render({"seven_day": {"used_percentage": 14, "resets_at": RESET_AT}})
        self.assertNotIn("5h枠", out)
        self.assertIn("週枠", out)

    def test_5h枠がnullや空でも週枠があれば出さない(self):
        for v in (None, {}, "x"):
            out = self._render({"five_hour": v, "seven_day": {"used_percentage": 14}})
            self.assertNotIn("5h枠", out, v)

    def test_両方届いていれば両方出す(self):
        out = self._render({"five_hour": {"used_percentage": 3, "resets_at": RESET_AT},
                            "seven_day": {"used_percentage": 2, "resets_at": RESET_AT}})
        self.assertIn("5h枠", out)
        self.assertIn("週枠", out)

    def test_両方無ければ両方NAで残す(self):
        out = self._render(None)
        self.assertIn("5h枠 N/A", out)
        self.assertIn("週枠 N/A", out)

    def test_5h枠だけなら週枠はNA(self):
        out = self._render({"five_hour": {"used_percentage": 3}})
        self.assertIn("5h枠", out)
        self.assertIn("週枠 N/A", out)



def _assistant(mid, ctx, out):
    return json.dumps({"type": "assistant", "message": {"id": mid, "usage": {
        "input_tokens": ctx, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
        "output_tokens": out}}})


class TestSessionReadPerOutput(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tp = os.path.join(self.tmp.name, "session.jsonl")
        p = mock.patch.object(statusline, "EFF_CACHE_DIR", os.path.join(self.tmp.name, "eff"))
        p.start()
        self.addCleanup(p.stop)

    def _write(self, lines, mode="w"):
        with open(self.tp, mode, encoding="utf-8") as f:
            f.write("".join(line + "\n" for line in lines))

    def _ratio(self):
        return statusline.session_read_per_output({"transcript_path": self.tp})

    def test_出力が少ないうちは出さない(self):
        self._write([_assistant("a", 100_000, 500)])
        self.assertIsNone(self._ratio())

    def test_入力側の合計を出力で割る(self):
        self._write([_assistant("a", 300_000, 1000), _assistant("b", 500_000, 1000)])
        self.assertEqual(self._ratio(), 400)

    def test_同じmessage_idは1回だけ数える(self):
        self._write([_assistant("a", 400_000, 2000), _assistant("a", 400_000, 2000)])
        self.assertEqual(self._ratio(), 200)

    def test_増えた分だけ読み足す(self):
        self._write([_assistant("a", 400_000, 2000)])
        self.assertEqual(self._ratio(), 200)
        self._write([_assistant("b", 800_000, 2000)], mode="a")
        self.assertEqual(self._ratio(), 300)

    def test_書きかけの最終行は次回に回す(self):
        self._write([_assistant("a", 400_000, 2000)])
        with open(self.tp, "a", encoding="utf-8") as f:
            f.write(_assistant("b", 800_000, 2000)[:40])
        self.assertEqual(self._ratio(), 200)

    def test_ファイルが無ければNone(self):
        self.assertIsNone(statusline.session_read_per_output({"transcript_path": self.tp + ".none"}))
        self.assertIsNone(statusline.session_read_per_output({}))

    def test_壊れたキャッシュは捨てて数え直す(self):
        self._write([_assistant("a", 400_000, 2000)])
        os.makedirs(statusline.EFF_CACHE_DIR)
        with open(os.path.join(statusline.EFF_CACHE_DIR, "sessionjsonl.json"), "w") as f:
            f.write('{"offset": null, "ctx": "x", "out": 1, "ids": 3}')
        self.assertEqual(self._ratio(), 200)

    def test_辞書でない行は読み飛ばす(self):
        self._write(['["assistant","usage"]', '"assistant usage"', _assistant("a", 400_000, 2000)])
        self.assertEqual(self._ratio(), 200)

    def test_しきい値の環境変数が不正なら既定値(self):
        for bad in ("", "abc", "nan", "inf", "0", "-5"):
            with mock.patch.dict(os.environ, {"STATUSLINE_EFF_WARN": bad}):
                self.assertEqual(statusline._env_threshold("STATUSLINE_EFF_WARN", 300.0), 300.0)
        with mock.patch.dict(os.environ, {"STATUSLINE_EFF_WARN": "250"}):
            self.assertEqual(statusline._env_threshold("STATUSLINE_EFF_WARN", 300.0), 250.0)

    def _wsub(self, name, lines, mode="w"):
        path = os.path.join(self.tmp.name, "session", "subagents", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, mode, encoding="utf-8") as f:
            f.write("".join(line + "\n" for line in lines))
        return path

    @property
    def data(self):
        return {"transcript_path": self.tp}

    def _meta(self):
        with mock.patch.object(statusline, "plan_name", return_value=None):
            return statusline.format_meta(self.data)

    def test_今回は直近のユーザー発言から後だけを数える(self):
        prompt = lambda text: json.dumps({"type": "user", "message": {"role": "user", "content": text}})
        tool = json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}})
        meta = json.dumps({"type": "user", "isMeta": True, "message": {"content": "auto"}})
        bash_out = json.dumps({"type": "user", "message": {"content": "<bash-stdout>ok</bash-stdout>"}})
        said_user = json.dumps({"type": "assistant", "message": {"id": "u", "content": [{"type": "text", "text": '"user"'}],
                                "usage": {"input_tokens": 5000, "output_tokens": 50}}})
        self._write([prompt("一つ目"), _assistant("a", 900_000, 9000),
                              prompt("二つ目"), _assistant("b", 100_000, 1000), tool, meta, bash_out,
                              _assistant("c", 200_000, 2000), said_user])
        self.assertEqual(statusline.turn_tokens(self.data), (305_000, 3050))
        self.assertIn("今回 読305.0k·出3.0k", self._meta())
        # 読み足しでも、新しい発言が来たら0から数え直す。応答が来るまでは出さない
        self._write([prompt([{"type": "text", "text": "三つ目"}])], mode="a")
        self.assertIsNone(statusline.turn_tokens(self.data))
        self._write([_assistant("d", 1_500_000, 400)], mode="a")
        self.assertEqual(statusline.turn_tokens(self.data), (1_500_000, 400))
        self.assertIn("今回 読1.5M·出400", self._meta())
        # セッション全体の値は今回の区切りに影響されない
        self.assertEqual(statusline.session_read_per_output(self.data), 2_705_000 / 12_450)

    def test_発言ではない行では今回を0に戻さない(self):
        user = lambda c: json.dumps({"type": "user", "message": {"content": c}})
        self._write([user("依頼"), _assistant("a", 100_000, 1000)])
        for c in ("<bash-input>ls</bash-input>", "<task-notification>\n<task-id>x</task-id>",
                  "[Request interrupted by user]", [{"type": "text", "text": "[Request interrupted by user]"}]):
            self._write([user(c)], mode="a")
            self.assertEqual(statusline.turn_tokens(self.data), (100_000, 1000), c)

    def test_トークン数の桁の切り替え(self):
        self.assertEqual([statusline._fmt_tokens(n) for n in (999, 1_000, 999_949, 999_950, 1_230_000)],
                         ["999", "1.0k", "999.9k", "1.0M", "1.2M"])

    def test_サブエージェントが無ければサブ込みは出さない(self):
        self._write([_assistant("a", 640_000, 2000)])
        self.assertIsNone(statusline.session_combined_per_output(self.data))
        self.assertIn("入/出 \033[33m320 区切りどき", self._meta())

    def test_サブ込みはメインとサブを足して割る(self):
        self._write([_assistant("a", 640_000, 2000)])
        self._wsub("agent-1.jsonl", [_assistant("s1", 100_000, 1000)])
        self._wsub("agent-2.jsonl", [_assistant("s2", 160_000, 1000)])
        self._wsub("other.jsonl", [_assistant("x", 9_000_000, 1)])
        self.assertEqual(statusline.session_combined_per_output(self.data), 225)
        self.assertIn("320(サブ込み225) 区切りどき", self._meta())
        # サブが進んだら読み足す。メインの値は変わらない
        self._wsub("agent-2.jsonl", [_assistant("s3", 100_000, 1000)], mode="a")
        self.assertEqual(statusline.session_combined_per_output(self.data), 200)
        self.assertEqual(statusline.session_read_per_output(self.data), 320)

    def test_消えたサブエージェントの分は合計から外す(self):
        self._write([_assistant("a", 640_000, 2000)])
        self._wsub("agent-1.jsonl", [_assistant("s1", 100_000, 1000)])
        self._wsub("agent-2.jsonl", [_assistant("s2", 160_000, 1000)])
        self.assertEqual(statusline.session_combined_per_output(self.data), 225)
        os.remove(os.path.join(self.tmp.name, "session", "subagents", "agent-2.jsonl"))
        self.assertEqual(statusline.session_combined_per_output(self.data), 740_000 / 3000)
        os.remove(os.path.join(self.tmp.name, "session", "subagents", "agent-1.jsonl"))
        self.assertIsNone(statusline.session_combined_per_output(self.data))

    def test_サブのキャッシュが壊れていても数え直す(self):
        self._write([_assistant("a", 640_000, 2000)])
        self._wsub("agent-1.jsonl", [_assistant("s1", 260_000, 2000)])
        os.makedirs(statusline.EFF_CACHE_DIR)
        with open(os.path.join(statusline.EFF_CACHE_DIR, "sessionjsonl.subs.json"), "w") as f:
            f.write('{"agent-1.jsonl": {"offset": -1}, "x": 3}')
        self.assertEqual(statusline.session_combined_per_output(self.data), 225)

    def test_閾値を超えたら次の一手を添える(self):
        self._write([_assistant("a", 640_000, 2000)])
        with mock.patch.object(statusline, "plan_name", return_value=None):
            meta = statusline.format_meta({"transcript_path": self.tp})
        self.assertIn("320 区切りどき", meta)

if __name__ == "__main__":
    unittest.main()
