# -*- coding: utf-8 -*-
"""Independent theme/background inference from paths and filenames.

Folder channels remain owned by ``catalog.video_category``.  This module only
adds optional facets alongside that navigation and never rewrites ``folder``.
"""
from __future__ import annotations

import re
import unicodedata
from pathlib import PurePath

TAXONOMY_VERSION = 26

# 只在目录名完全相同时才算数的词：单独出现在片名里太容易误判（成人礼、长大成人）。
# 「成人」总标签已拆成 AV/情色/多人/重口/自慰 + 二次判定的弱词/伦理；目录名仍叫 成人/AV 的归到 AV。
# 简繁/日文不自动互通，文件夹专用词也要写全。
FOLDER_ONLY_KEYS: dict[str, frozenset[str]] = {
    "AV": frozenset({"成人", "av", "エロ", "アダルト", "里番", "裏番", "裡番", "エロアニメ"}),
    "伦理": frozenset({"伦理", "倫理"}),
    "多人": frozenset({"多人", "乱交"}),
    "情色": frozenset({"情色", "三级", "三級"}),
    "重口": frozenset({"重口", "陵辱", "凌辱"}),
    "自慰": frozenset({"自慰", "オナニー"}),
}

# Broad content subjects.  Keep this intentionally smaller and more stable
# than the legacy genre vocabulary so the right-side filter remains useful.
THEME_DEFS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("动作", ("动作", "武打", "打斗", "搏击", "action")),
    ("喜剧", ("喜剧", "搞笑", "幽默", "comedy")),
    ("爱情", ("爱情", "恋爱", "浪漫", "言情", "romance", "love")),
    ("剧情", ("剧情", "文艺", "drama")),
    ("科幻", ("科幻", "星际", "太空", "宇宙", "science fiction", "sci-fi", "scifi")),
    ("奇幻", ("奇幻", "魔幻", "魔法", "玄幻", "修仙", "修真", "fantasy")),
    ("悬疑", ("悬疑", "推理", "侦探", "mystery", "detective")),
    ("恐怖", ("恐怖", "灵异", "鬼片", "吸血鬼", "horror")),
    ("惊悚", ("惊悚", "thriller")),
    ("犯罪", ("犯罪", "警匪", "刑侦", "黑帮", "crime", "gangster")),
    ("战争", ("战争", "战火", "抗战", "二战", "军事", "war")),
    ("冒险", ("冒险", "探险", "adventure")),
    ("武侠", ("武侠", "仙侠", "功夫", "江湖", "wuxia", "kung fu", "kungfu")),
    ("动画", ("动画", "动漫", "卡通", "animation", "anime")),
    ("纪录片", ("纪录片", "纪实", "documentary")),
    ("家庭", ("家庭", "亲情", "family")),
    ("儿童", ("儿童", "少儿", "kids")),
    ("音乐", ("音乐", "歌舞", "演唱会", "music", "musical")),
    ("运动", ("运动", "体育", "足球", "篮球", "赛车", "sports")),
    ("历史", ("历史", "传记", "年代", "history", "biography")),
    ("灾难", ("灾难", "末日", "disaster", "apocalypse")),
    ("励志", ("励志", "奋斗", "inspirational")),
    ("治愈", ("治愈", "温馨", "healing")),
    ("青春", ("青春", "youth")),
    ("超级英雄", ("超级英雄", "超英", "漫威", "superhero")),
    ("谍战", ("谍战", "间谍", "特工", "spy")),
    ("神话", ("神话", "童话", "myth", "fairy tale")),
    ("美食", ("美食", "料理", "烹饪", "food")),
    ("综艺", ("综艺", "真人秀", "脱口秀", "晚会", "春晚", "相声", "小品", "reality show", "standup")),
    ("戏曲", ("戏曲", "京剧", "越剧", "黄梅戏")),
    ("短片", ("短片", "微电影")),
)

# 成人类主题单独维护：以后只改这里。设置开关关闭时筛选条不展示这些标签。
# 简繁/日文不自动转换，凡字形不同的都要写全。可同时命中多个（主题上限仍是 4）。
#
# 匹配分两档：
# 1) ADULT_THEME_DEFS：强特征词，可直接判成人
# 2) WEAK_ADULT_THEME_DEFS / ETHICS_KEYWORDS：易误伤词，仅当已是成人后再补标
ADULT_THEME_DEFS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("AV", (
        # 中文/英文
        "成人片", "成人影片", "成人电影", "成人電影", "成人视频", "成人視頻",
        "无码", "無碼", "有码", "有碼", "18禁", "伦理片", "倫理片", "肏",
        "r18", "r-18", "nsfw", "porn", "jav", "xxx", "性感", "穴妹",
        "榨精", "好色", "抽插", "高潮", "啪啪", "鸡巴", "雞巴", "爆操", "性知识",
        "性欲", "性慾", "巨乳", "母狗", "勃起", "裸体", "裸體", "淫荡", "淫蕩", "超色",
        "后入", "後入", "口交", "乳交", "足交", "肛交", "深喉", "颜射", "顏射",
        "中出", "内射", "內射", "潮吹", "射精", "精液", "呻吟", "露出",
        "痴女", "癡女", "痴汉", "癡漢", "熟女", "人妻", "肉棒", "巨根",
        "骚穴", "騷穴", "灌满", "灌滿", "魅魔", "魅惑", "肉体", "肉欲",
        "侮辱", "诱惑", "誘惑", "刺激", "欲望", "慾望", "舔"," 玩弄",
        "约炮", "約炮", "炮友", "性爱", "性愛", "做爱", "做愛","出轨",
        # 含蓄片名补充词：片名不带露骨词时也能判成人
        "无套", "無套", "玩操", "勾引", "女妓", "高跟",
        # 语义明确的成人词。故意不含「插/操/逼」这类单字：
        # 它们在「插入排序」「字符串操作」等技术教程里会大面积误伤。
        "强奸", "強姦", "淫乱", "淫亂", "破处", "破處", "打炮", "吸精",
        "强干", "強幹", "偷情", "色诱", "色誘", "双穴", "雙穴", "轮插", "輪插",
        "双飞", "雙飛", "群p", "3p", "4p", "上床", "性事", "下海",
        # 原里番/动画向也先归 AV，再由近亲词二次打伦理
        "里番", "裏番", "裡番", "工口", "hentai",
        "エロアニメ", "成人向け", "二次元エロ",
        # 日语（常见片名词）
        "エロ", "アダルト", "無修正", "有修正", "中出し", "顔射", "口内射精",
        "フェラ", "フェラチオ", "パイズリ", "手コキ", "足コキ", "アナル",
        "潮吹き", "絶頂", "挿入", "発射", "セックス", "生ハメ", "ハメ撮り",
        "爆乳", "美乳", "盗撮", "風俗", "ソープ", "デリヘル", "素人",
    )),
    ("情色", (
        "情色", "色情", "三级片", "性幻想", "三級片", "erotic", "激情",
    )),
    ("多人", (
        "多人", "双飞", "雙飛", "双奸", "雙奸", "雙姦",
        "轮奸", "輪奸", "輪姦", "群交", "2P", "3P", "4P",
        "乱交", "ハーレム",
    )),
    ("重口", (
        "重口", "乱伦", "亂倫", "调教", "調教", "幼奸", "幼姦", "萝莉", "蘿莉",
        "捆绑", "捆綁", "绿帽", "綠帽", "ntr", "性奴", "性虐", "SM", "菊花", "爆菊",
        "近親相姦", "近亲相奸", "緊縛", "拘束", "陵辱", "凌辱", "肉便器", "孕ませ", "寝取られ",
    )),
    ("自慰", (
        "自慰", "手淫", "自摸", "打飞机", "打飛機",
        "onanie", "masturbation", "挑逗",
        "オナニー", "オナニ", "假鸡巴",
    )),
)

# 易误伤词：单独出现时不算；只有已命中其他成人强标签后才补对应标签。
WEAK_ADULT_THEME_DEFS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("AV", ("女仆", "女僕", "女神", "野兽", "野獸", "同人誌")),
    ("情色", ("セクシー", "官能")),
    ("自慰", ("solo",)),
)

# 伦理：仅在已命中其他成人类标签（或目录就是伦理）后再匹配近亲词。
ETHICS_THEME_LABEL = "伦理"
ETHICS_KEYWORDS: tuple[str, ...] = (
    "伦理", "倫理", "乱伦", "亂倫", "近亲", "近親", "近亲相奸", "近親相姦",
    "母女", "父女", "母子", "父子", "兄妹", "姐弟", "兄妹恋", "姐弟恋",
    "继母", "繼母", "继父", "繼父", "婆婆", "公公", "儿媳", "兒媳", "女婿",
    "姑侄", "叔侄", "舅甥", "姨妈", "姨媽", "叔叔", "伯伯", 
    "亲妹", "親妹", "亲姐", "親姐", "亲弟", "親弟", "亲哥", "親哥",
    "内亲", "內親", "血亲", "血親", "骨肉", "儿子", "爸爸","妈妈",
)

THEME_DEFS = THEME_DEFS + ADULT_THEME_DEFS + ((ETHICS_THEME_LABEL, ETHICS_KEYWORDS),)
ADULT_THEME_LABELS: frozenset[str] = frozenset(
    name for name, _ in ADULT_THEME_DEFS
) | {ETHICS_THEME_LABEL}
PRIMARY_ADULT_THEME_LABELS: frozenset[str] = frozenset(name for name, _ in ADULT_THEME_DEFS)

# Narrative settings/contexts, deliberately separate from content subjects.
BACKGROUND_DEFS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("校园", ("校园", "学校", "学生", "school", "campus")),
    ("职场", ("职场", "办公室", "商战", "workplace", "office")),
    ("都市", ("都市", "城市", "urban", "city")),
    ("乡村", ("农村", "乡村", "乡土", "village", "rural")),
    ("医疗", ("医院", "医生", "医疗", "hospital", "medical")),
    ("宫廷", ("宫廷", "宫斗", "后宫", "皇宫", "palace")),
    ("古代", ("古装", "古代", "朝代", "costume", "period drama")),
    ("民国", ("民国",)),
    ("警务", ("警察", "警匪", "公安", "刑侦", "police")),
    ("军旅", ("军旅", "军事", "部队", "战场", "military")),
    ("律政", ("律政", "法庭", "courtroom")),
    ("西部", ("西部", "牛仔", "western")),
    ("公路", ("公路", "自驾", "road trip")),
    ("旅行", ("旅行", "旅游", "travel")),
    ("自然", ("自然", "动物", "野生", "nature", "wildlife")),
    ("太空", ("星际", "太空", "宇宙", "space")),
    ("未来", ("未来", "赛博朋克", "机甲", "机器人", "future", "futuristic", "cyberpunk", "robot", "mecha")),
    ("末日", ("末日", "丧尸", "僵尸", "apocalypse", "zombie")),
    ("海洋", ("海洋", "海岛", "水下", "ocean", "underwater")),
)

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)?")


def _norm(value: str) -> str:
    return unicodedata.normalize("NFKC", value or "").casefold().strip()


def _compile_axis(definitions):
    """Normalize fixed vocabulary and compile word boundaries once per process."""
    rules = []
    for label, keywords in definitions:
        keys = frozenset(_norm(key) for key in keywords if key)
        words = frozenset(key for key in keys if key.isascii() and " " not in key)
        phrases = tuple(
            re.compile(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])")
            for key in keys if key.isascii() and " " in key
        )
        substrings = tuple(key for key in keys if not key.isascii())
        rules.append((label, keys, words, phrases, substrings))
    return rules


_THEME_RULES = _compile_axis(THEME_DEFS)
_BACKGROUND_RULES = _compile_axis(BACKGROUND_DEFS)
_WEAK_ADULT_RULES = _compile_axis(WEAK_ADULT_THEME_DEFS)
_ETHICS_KEYS = frozenset(_norm(key) for key in ETHICS_KEYWORDS if key)
_ETHICS_WORDS = frozenset(key for key in _ETHICS_KEYS if key.isascii() and " " not in key)
_ETHICS_SUBSTRINGS = tuple(key for key in _ETHICS_KEYS if not key.isascii())


def _keywords_hit(
    *,
    words: frozenset[str],
    substrings: tuple[str, ...],
    tokens: set[str],
    filename: str,
    folder_path: str,
    phrases: tuple = (),
    text: str = "",
) -> bool:
    if words and not words.isdisjoint(tokens):
        return True
    if phrases and any(p.search(text) for p in phrases):
        return True
    if any(key in filename for key in substrings):
        return True
    if any(key in folder_path for key in substrings):
        return True
    return False


def _ensure_theme(themes: list[str], label: str, limit: int = 4) -> list[str]:
    """追加主题；已满时优先挤掉非成人类，给二次成人标签留位。"""
    if label in themes:
        return themes
    if len(themes) < limit:
        return themes + [label]
    for index in range(len(themes) - 1, -1, -1):
        if themes[index] not in ADULT_THEME_LABELS:
            return themes[:index] + [label] + themes[index + 1 :]
    return themes[:-1] + [label]


def classify_video_taxonomy(rel: str, name: str = "") -> tuple[list[str], list[str]]:
    """Both axes share path normalization, tokenization and scoring precedence.

    成人匹配分两档：强词直接命中；弱词/近亲词仅在已是成人（或伦理目录）后再补标，
    避免 solo/女仆/母女情深 等普通片名误伤。
    """
    normalized_rel = _norm((rel or "").replace("\\", "/"))
    filename = _norm(name or PurePath(normalized_rel).stem)
    parts = [part for part in normalized_rel.split("/") if part]
    folders = set(parts[:-1])
    folder_path = "/".join(parts[:-1])
    text = f"{' '.join(parts)} {filename}"
    tokens = set(_TOKEN_RE.findall(text))

    def detect(rules, limit: int, skip_labels: frozenset[str] = frozenset()) -> list[str]:
        # Preserve definition order within each score, including ties at the limit.
        exact, direct, partial = [], [], []
        for label, keys, words, phrases, substrings in rules:
            if label in skip_labels:
                continue
            if not keys.isdisjoint(folders) or not FOLDER_ONLY_KEYS.get(label, frozenset()).isdisjoint(folders):
                exact.append(label)
            elif not words.isdisjoint(tokens) or any(p.search(text) for p in phrases):
                direct.append(label)
            elif any(key in filename for key in substrings):
                direct.append(label)
            elif any(key in folder_path for key in substrings):
                partial.append(label)
        return (exact + direct + partial)[:limit]

    themes = detect(_THEME_RULES, 4, skip_labels=frozenset({ETHICS_THEME_LABEL}))
    backgrounds = detect(_BACKGROUND_RULES, 3)

    ethics_folder = not FOLDER_ONLY_KEYS.get(ETHICS_THEME_LABEL, frozenset()).isdisjoint(folders)
    primary_adult = any(label in PRIMARY_ADULT_THEME_LABELS for label in themes)
    allow_secondary = primary_adult or ethics_folder

    if allow_secondary:
        for label, _keys, words, phrases, substrings in _WEAK_ADULT_RULES:
            if label in themes:
                continue
            if _keywords_hit(
                words=words,
                substrings=substrings,
                tokens=tokens,
                filename=filename,
                folder_path=folder_path,
                phrases=phrases,
                text=text,
            ):
                themes = _ensure_theme(themes, label)

        ethics_hit = _keywords_hit(
            words=_ETHICS_WORDS,
            substrings=_ETHICS_SUBSTRINGS,
            tokens=tokens,
            filename=filename,
            folder_path=folder_path,
        ) or ethics_folder
        if ethics_hit:
            themes = _ensure_theme(themes, ETHICS_THEME_LABEL)

    return themes, backgrounds


def ensure_video_taxonomy(video: dict) -> tuple[list[str], list[str]]:
    """Return current taxonomy, refreshing old index rows when rules change."""
    themes = video.get("themes")
    backgrounds = video.get("backgrounds")
    try:
        version = int(video.get("taxonomy_ver") or 0)
    except (TypeError, ValueError):
        version = 0
    if (
        version == TAXONOMY_VERSION
        and isinstance(themes, list)
        and isinstance(backgrounds, list)
    ):
        return [str(value) for value in themes if value], [
            str(value) for value in backgrounds if value
        ]
    themes, backgrounds = classify_video_taxonomy(
        video.get("rel") or "",
        video.get("name") or "",
    )
    video["themes"] = themes
    video["backgrounds"] = backgrounds
    video["taxonomy_ver"] = TAXONOMY_VERSION
    video.pop("_q", None)
    return themes, backgrounds


def taxonomy_facets(videos: list[dict], axis: str) -> list[dict]:
    """Count one taxonomy axis using its stable display order."""
    field = "backgrounds" if axis == "backgrounds" else "themes"
    definitions = BACKGROUND_DEFS if field == "backgrounds" else THEME_DEFS
    counts: dict[str, int] = {}
    for video in videos:
        themes, backgrounds = ensure_video_taxonomy(video)
        values = backgrounds if field == "backgrounds" else themes
        for value in values:
            counts[value] = counts.get(value, 0) + 1
    order = {name: index for index, (name, _) in enumerate(definitions)}
    return [
        {"id": name, "name": name, "count": count}
        for name, count in sorted(
            counts.items(),
            key=lambda item: (order.get(item[0], 999), -item[1], item[0]),
        )
        if count > 0
    ]


def taxonomy_facets_pair(videos: list[dict]) -> tuple[list[dict], list[dict]]:
    """Count both taxonomy axes in a single pass.

    The previous ``_build_tree_payload`` flow called
    ``taxonomy_facets(videos, "themes")`` and
    ``taxonomy_facets(videos, "backgrounds")`` separately, each iterating
    the entire video list and calling ``ensure_video_taxonomy``.

    This folded single pass also emits a structured PERF line
    ``taxonomy_facets_pair_detail`` that splits the total time into:
      - ``cold``  : videos whose taxonomy_ver != TAXONOMY_VERSION (need
                    ``classify_video_taxonomy`` regex matching)
      - ``hot``   : videos already classified (read cached fields only)
      - ``classify_ms`` : time spent inside classify_video_taxonomy (cold)
      - ``iterate_ms``  : time spent counting + reading cached fields (hot)

    This lets the log tell whether a slow ``facets_ms`` is dominated by
    cold classification (one-time cost, expected on first tree_build) or
    by per-item overhead even when everything is cached (would indicate
    a real algorithmic problem worth optimising).
    """
    import time
    from vg.diagnostics import emit

    t_start = time.perf_counter()
    theme_counts: dict[str, int] = {}
    bg_counts: dict[str, int] = {}
    cold_count = 0
    hot_count = 0
    classify_ms = 0.0
    for video in videos:
        try:
            already = (
                int(video.get("taxonomy_ver") or 0) == TAXONOMY_VERSION
                and isinstance(video.get("themes"), list)
                and isinstance(video.get("backgrounds"), list)
            )
        except (TypeError, ValueError):
            already = False
        if already:
            hot_count += 1
        else:
            cold_count += 1
            tc = time.perf_counter()
        themes, backgrounds = ensure_video_taxonomy(video)
        if not already:
            classify_ms += (time.perf_counter() - tc) * 1000.0
        for value in themes:
            theme_counts[value] = theme_counts.get(value, 0) + 1
        for value in backgrounds:
            bg_counts[value] = bg_counts.get(value, 0) + 1
    iterate_ms = (time.perf_counter() - t_start) * 1000.0 - classify_ms
    emit(
        "PERF",
        "taxonomy_facets_pair_detail",
        force=True,
        videos=len(videos),
        cold=cold_count,
        hot=hot_count,
        classify_ms=f"{classify_ms:.1f}",
        iterate_ms=f"{iterate_ms:.1f}",
        total_ms=f"{classify_ms + iterate_ms:.1f}",
    )
    theme_order = {name: index for index, (name, _) in enumerate(THEME_DEFS)}
    bg_order = {name: index for index, (name, _) in enumerate(BACKGROUND_DEFS)}
    themes_facets = [
        {"id": name, "name": name, "count": count}
        for name, count in sorted(
            theme_counts.items(),
            key=lambda item: (theme_order.get(item[0], 999), -item[1], item[0]),
        )
        if count > 0
    ]
    backgrounds_facets = [
        {"id": name, "name": name, "count": count}
        for name, count in sorted(
            bg_counts.items(),
            key=lambda item: (bg_order.get(item[0], 999), -item[1], item[0]),
        )
        if count > 0
    ]
    return themes_facets, backgrounds_facets
