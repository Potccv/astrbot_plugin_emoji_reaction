"""把用户写的表情解析成 OneBot/NapCat 的 ``(emoji_id, emoji_type)``。

QQ 的表情回应（俗称「贴表情」）有两个互不相通的 ID 空间：

===========  ==========================  ==========================================
emoji_type   含义                        emoji_id 形态
===========  ==========================  ==========================================
``"1"``      经典「小黄脸」表情           ``0``–``417`` 的小整数（如 赞 = 76）
``"2"``      emoji 表情                  该字符的 Unicode 码点十进制值（🔞 = U+1F51E = 128286）
===========  ==========================  ==========================================

其中 type 2 的 ID **不是**某种私有编号，就是码点本身，所以任意 Unicode emoji 都能算出来；
type 1 则必须查表。本模块把三种用户输入统一解析成上面的坐标：

1. 表情字符本身 —— ``🔞``、``㊗️``、``❔``
2. 中文 / 英文名称 —— ``赞``、``问号``、``thumbup``
3. 数字 ID 原样透传 —— ``76``、``128286``

名称表直接读 QQ 自己的资源文件，因此和客户端看到的叫法一致。
"""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass, field

# QQ 客户端「贴表情」面板配置：含小黄脸与 emoji 两组的正式名称
DEFAULT_PANEL_CONFIG = (
    "/opt/QQ/resources/app/resource/default-emojis/default_config.json"
)

# NapCat/QQ 运行时表情表：含 sysface（小黄脸）与 emoji 两张表
DEFAULT_FACE_CONFIG = (
    "/root/.config/QQ/nt_qq/global/nt_data/Emoji/emoji-resource/face_config.json"
)

#: Unicode 变体选择符。``㊗️`` 实际是 ``U+3297 U+FE0F``，取码点前必须去掉。
_VARIATION_SELECTORS = frozenset({"\ufe0e", "\ufe0f"})

#: 零宽连接符，用于组合表情（👨‍👩‍👧）。QQ 的回应接口不接受多码点序列。
_ZWJ = "\u200d"

#: 区域指示符范围，成对组成国旗（🇨🇳），同样是多码点。
_REGIONAL_INDICATOR = range(0x1F1E6, 0x1F200)

#: 键帽序列（1️⃣）里的组合用圈。
_KEYCAP = "\u20e3"

#: 常见口语说法 -> 表里的正式名称。查表前先过一层。
NAME_ALIASES = {
    "点赞": "赞",
    "大拇指": "赞",
    "thumbup": "赞",
    "thumbsup": "赞",
    "like": "赞",
    "笑脸": "微笑",
    "笑": "微笑",
    "疑问": "问号",
    "恭喜": "庆祝",
    "祝贺": "庆祝",
    "哈哈": "呲牙",
    "大哭": "大哭",
    "生气": "发怒",
    "愤怒": "发怒",
    "爱心": "爱心",
    "喜欢": "爱心",
}

_FULLWIDTH = str.maketrans({"／": "/", "：": ":", "！": "!", "　": " "})


def _norm_name(text: str) -> str:
    """把名称规范化成查表用的键：去包裹符、去空白、统一小写。"""
    s = (text or "").translate(_FULLWIDTH).strip()
    s = s.strip("/").strip(":").strip()
    s = "".join(s.split()).lower()
    return s


@dataclass(frozen=True)
class EmojiCandidate:
    """一个已定位到具体 ID 空间的表情。"""

    emoji_id: str
    """交给协议端的 emoji_id。"""

    emoji_type: str
    """``"1"`` = 小黄脸，``"2"`` = emoji。"""

    name: str = ""
    """QQ 表里的名称，如 ``/赞``。"""

    char: str = ""
    """对应的字符，仅 emoji 组有。"""

    source: str = ""
    """解析依据，用于排查问题。"""

    kind: str = ""
    """分类标签：小黄脸 / 超级表情 / emoji。留空时按 emoji_type 推断。"""

    def describe(self) -> str:
        label = self.name or self.char or self.emoji_id
        kind = self.kind or ("小黄脸" if self.emoji_type == "1" else "emoji")
        return f"{label}({kind} id={self.emoji_id})"


@dataclass
class ResolveResult:
    """解析结果。``ok`` 为 False 时 ``reason`` 说明为什么无法识别。"""

    ok: bool
    candidate: EmojiCandidate | None = None
    reason: str = ""
    note: str = ""
    alternatives: list[EmojiCandidate] = field(default_factory=list)

    def as_dict(self) -> dict:
        d: dict = {"ok": self.ok}
        if self.candidate:
            d["emoji_id"] = self.candidate.emoji_id
            d["emoji_type"] = self.candidate.emoji_type
            d["matched"] = self.candidate.describe()
            d["resolved_by"] = self.candidate.source
        if self.note:
            d["note"] = self.note
        if self.reason:
            d["reason"] = self.reason
        if self.alternatives:
            d["alternatives"] = [c.describe() for c in self.alternatives]
        return d


class EmojiResolver:
    """基于 QQ 本地资源文件的表情解析器。"""

    def __init__(
        self,
        panel_config_path: str = DEFAULT_PANEL_CONFIG,
        face_config_path: str = DEFAULT_FACE_CONFIG,
    ) -> None:
        self.panel_config_path = panel_config_path
        self.face_config_path = face_config_path

        self._by_name: dict[str, list[EmojiCandidate]] = {}
        self._by_char: dict[str, EmojiCandidate] = {}
        self._type1: dict[int, EmojiCandidate] = {}
        self._type2: dict[int, EmojiCandidate] = {}

        self.loaded = False
        self.load_error = ""
        self.sources_used: list[str] = []

    # ------------------------------------------------------------------ 加载

    def load(self) -> None:
        """读取 QQ 资源文件建索引。任一文件缺失都不致命，只是名称覆盖率下降。"""
        self._by_name.clear()
        self._by_char.clear()
        self._type1.clear()
        self._type2.clear()
        self.sources_used = []

        errors: list[str] = []
        for loader, path in (
            (self._load_panel, self.panel_config_path),
            (self._load_face_config, self.face_config_path),
        ):
            try:
                loader(path)
                self.sources_used.append(path)
            except FileNotFoundError:
                errors.append(f"缺少文件 {path}")
            except Exception as exc:  # noqa: BLE001 - 表损坏不应拖垮插件
                errors.append(f"解析 {path} 失败: {exc}")

        self._apply_aliases()
        self.loaded = bool(self._type1 or self._type2)
        self.load_error = "; ".join(errors)

    def _add(
        self,
        emoji_id: str,
        emoji_type: str,
        name: str,
        char: str,
        source: str,
        kind: str = "",
    ) -> None:
        eid = str(emoji_id).strip()
        if not (eid.isascii() and eid.isdigit()):
            return
        cand = EmojiCandidate(
            emoji_id=eid,
            emoji_type=emoji_type,
            name=(name or "").strip(),
            char=char or "",
            source=source,
            kind=kind,
        )
        bucket = self._type1 if emoji_type == "1" else self._type2
        bucket.setdefault(int(eid), cand)

        key = _norm_name(name)
        if key:
            slot = self._by_name.setdefault(key, [])
            if cand not in slot:
                slot.append(cand)

        if char:
            self._by_char.setdefault(char, cand)

    def _load_panel(self, path: str) -> None:
        """客户端「贴表情」面板。名称最贴近用户在 QQ 里看到的叫法。"""
        with open(path, encoding="utf-8") as fp:
            data = json.load(fp)

        groups = (data.get("normalPanelResult") or {}).get("SysEmojiGroupList") or []
        for group in groups:
            group_name = group.get("groupName") or ""
            for item in group.get("SysEmojiList") or []:
                name = item.get("describe") or ""
                if group_name == "小黄脸表情":
                    # emojiId 是数字 ID，qcid 恒为 0
                    self._add(item.get("emojiId"), "1", name, "", "panel/小黄脸", "小黄脸")
                elif group_name == "emoji 表情":
                    # 反过来：emojiId 是字符，qcid 才是码点
                    self._add(
                        item.get("qcid"), "2", name, item.get("emojiId") or "", "panel/emoji", "emoji"
                    )
                # 「超级表情」是 AniSticker，回应接口的 type 语义不同，跳过

    def _load_face_config(self, path: str) -> None:
        """运行时表情表。作为面板的补充，能多覆盖一些面板里没有的条目。"""
        with open(path, encoding="utf-8") as fp:
            data = json.load(fp)

        for item in data.get("sysface") or []:
            # 带 AniStickerType 的是「超级表情」（如 /骰子 /包剪锤），
            # 它们在回应接口里仍走 type 1，但叫成小黄脸会误导，所以分开标注。
            kind = "超级表情" if item.get("AniStickerType") else "小黄脸"
            self._add(
                item.get("QSid"), "1", item.get("QDes") or "", "", "face_config/sysface", kind
            )

        for item in data.get("emoji") or []:
            char = str(item.get("QSid") or "")
            self._add(
                item.get("QCid"), "2", item.get("QDes") or "", char, "face_config/emoji", "emoji"
            )

    def _apply_aliases(self) -> None:
        for alias, canonical in NAME_ALIASES.items():
            key, target = _norm_name(alias), _norm_name(canonical)
            if key in self._by_name:
                continue
            if target in self._by_name:
                self._by_name[key] = self._by_name[target]

    # ------------------------------------------------------------------ 查询

    @property
    def stats(self) -> dict:
        return {
            "type1": len(self._type1),
            "type2": len(self._type2),
            "names": len(self._by_name),
            "chars": len(self._by_char),
            "sources": list(self.sources_used),
            "error": self.load_error,
        }

    def resolve(self, text: str) -> ResolveResult:
        """把用户输入解析成 ID 坐标。"""
        raw = (text or "").strip()
        if not raw:
            return ResolveResult(ok=False, reason="没有收到要贴的表情")

        # 1) 纯数字 -> ID 原样透传（含类型推断）
        #    只认 ASCII 数字：全角数字 int() 也能转，但协议端并不认，会静默贴错
        if raw.isascii() and raw.isdigit():
            return self._resolve_numeric(raw)

        # 2) 含 emoji 字符 -> 直接用码点
        char_hit = self._resolve_char(raw)
        if char_hit is not None:
            return char_hit

        # 3) 当成名称查表
        name_hit = self._resolve_name(raw)
        if name_hit is not None:
            return name_hit

        return ResolveResult(
            ok=False,
            reason=(
                f"无法把 {raw!r} 识别成表情。可以直接给表情本身（如 🔞）、"
                f"中文名（如 赞、问号）或数字 ID（如 76、128286）。"
            ),
        )

    def _resolve_numeric(self, raw: str) -> ResolveResult:
        num = int(raw)
        if num in self._type2:
            cand = self._type2[num]
            note = "（同一 ID 也存在于小黄脸空间，已按 emoji 组优先）" if num in self._type1 else ""
            return ResolveResult(ok=True, candidate=cand, note=note)
        if num in self._type1:
            return ResolveResult(ok=True, candidate=self._type1[num])

        # 表里没有：按 NapCat 自己的位数规则推断，但明确告知风险
        inferred = "2" if len(raw) > 3 else "1"
        cand = EmojiCandidate(
            emoji_id=raw,
            emoji_type=inferred,
            source=f"未登记，按位数推断 type={inferred}",
        )
        return ResolveResult(
            ok=True,
            candidate=cand,
            note=(
                f"ID {raw} 不在 QQ 本地表情表中，已按 NapCat 的位数规则推断为 type={inferred}；"
                "QQ 服务端可能拒绝，建议改用表情本身或名称。"
            ),
        )

    def _resolve_char(self, raw: str) -> ResolveResult | None:
        stripped = "".join(ch for ch in raw if ch not in _VARIATION_SELECTORS)

        if _ZWJ in stripped:
            return ResolveResult(
                ok=False,
                reason=(
                    "QQ 的贴表情不支持组合表情（👨‍👩‍👧 这类由零宽连接符拼起来的多码点序列）："
                    "表情 ID 只能承载单个码点。"
                ),
            )
        if any(ord(ch) in _REGIONAL_INDICATOR for ch in stripped):
            return ResolveResult(
                ok=False,
                reason=(
                    "QQ 的贴表情不支持国旗类表情（🇨🇳 由两个区域指示符组成）："
                    "表情 ID 只能承载单个码点。"
                ),
            )
        if _KEYCAP in stripped:
            return ResolveResult(
                ok=False,
                reason=(
                    "QQ 的贴表情不支持键帽数字/字母（如 6️⃣）：它由 3 个码点组成"
                    "（U+0036 U+FE0F U+20E3），而表情 ID 只能承载单个码点；"
                    "写入接口也不允许指定 emoji_type，所以无法绕开。"
                    "注意 emoji_id=6 得到的是小黄脸 /害羞，不是数字 6。"
                ),
            )

        # 先找表里登记过的字符，优先于「随便挑一个符号字符」
        for ch in stripped:
            cand = self._by_char.get(ch)
            if cand is not None:
                return ResolveResult(ok=True, candidate=cand)

        # 表外字符：像「符号 / 序号」的就按码点当 emoji 试。
        # 除 So（绝大多数 emoji）外还要收 No —— ⑥①⑴❶ 这类带圈带括号的序号属于
        # No，用户很自然会把它当「数字 emoji」用；非 ASCII 数字（如全角 ６）同理。
        # 刻意不收 Sm/Sk/Sc，否则 + = ^ $ 这些普通符号会被误当成表情。
        for ch in stripped:
            cat = unicodedata.category(ch)
            if cat in ("So", "No") or (cat == "Nd" and not ch.isascii()):
                cp = ord(ch)
                cand = EmojiCandidate(
                    emoji_id=str(cp),
                    emoji_type="2",
                    char=ch,
                    name=unicodedata.name(ch, ""),
                    source=f"Unicode 码点 U+{cp:04X}（本地表未登记）",
                )
                return ResolveResult(
                    ok=True,
                    candidate=cand,
                    note="该表情不在 QQ 本地表中，按 Unicode 码点推断；QQ 服务端可能拒绝。",
                )

        return None

    def _resolve_name(self, raw: str) -> ResolveResult | None:
        key = _norm_name(raw)
        if not key:
            return None
        hits = self._by_name.get(key)
        if not hits:
            return None
        return ResolveResult(
            ok=True,
            candidate=hits[0],
            alternatives=hits[1:],
        )
