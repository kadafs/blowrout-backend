import os
import json
import re
from collections import Counter

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'data', 'basketball')

RESERVE_TOKENS = frozenset({
    '2', 'ii', 'iii', 'b', 'u21', 'u20', 'u19', 'u18', 'u17', 'u16',
    'espoirs', 'academy', 'youth', 'reserves', 'jr', 'juniors',
})

GENERIC_CLUB_WORDS = frozenset({
    'basket', 'basketball', 'athletic', 'united', 'sport', 'sports',
    'club', 'team', 'bc', 'bk', 'sk', 'fc', 'ac', 'sc', 'kk', 'cb',
    'elitzur', 'hapoel', 'maccabi', 'dynamo', 'dinamo', 'spartak',
    'lokomotiv', 'cska', 'zenit', 'unics', 'stade', 'racing', 'union',
    'olympique', 'real', 'inter', 'city', 'state', 'north', 'south',
    'east', 'west', 'central', 'women', 'woman', 'ladies',
})

MIN_SDI_GAMES = 5


def normalize_name(name):
    if not name:
        return ""
    n = name.lower().strip()
    n = re.sub(r'\bii\b', '2', n)
    n = re.sub(r'\biii\b', '3', n)
    n = re.sub(r'\biv\b', '4', n)
    n = re.sub(r'\bi\b', '1', n)
    n = re.sub(r'[.,/()\'"\[\]]', ' ', n)
    return ' '.join(n.split())


def extract_reserve_tag(name: str) -> str:
    """Return sorted reserve/youth markers so B/II/U21 teams never cross-match senior teams."""
    if not name:
        return ""
    raw_tokens = re.sub(r'[^a-z0-9\s]', ' ', name.lower()).split()
    tags = sorted({t for t in raw_tokens if t in RESERVE_TOKENS})
    return "|".join(tags)


def has_women_marker(name: str) -> bool:
    if not name:
        return False
    low = name.lower().strip()
    return bool(re.search(r'(?:\s+w|\s+\(w\)|\s+women|\s+woman|\s+ladies)$', low))


def _record_compatible(
    rec: dict,
    query_name: str,
    is_women=None,
    is_ncaa=None,
    min_games: int = MIN_SDI_GAMES,
) -> bool:
    if not rec:
        return False
    if (rec.get("games_tracked") or 0) < min_games:
        return False
    rec_name = rec.get("team", "")
    # 1. Strict reserve / B-team / youth team boundary
    if extract_reserve_tag(query_name) != extract_reserve_tag(rec_name):
        return False
    # 2. Strict gender boundary
    q_women = bool(is_women) or has_women_marker(query_name)
    r_women = (rec.get("gender") == "W") or has_women_marker(rec_name)
    if q_women != r_women:
        return False
    # 3. Strict NCAA vs non-NCAA pro isolation
    if is_ncaa is not None:
        r_is_ncaa = (rec.get("source") == "ncaa-api")
        if bool(is_ncaa) != r_is_ncaa:
            return False
    return True


def generate_team_keys(team_name):
    keys = set()
    raw = team_name.lower().strip()
    keys.add(raw)

    norm = normalize_name(raw)
    keys.add(norm)

    # Roman numeral equivalents
    r2 = re.sub(r'\b2\b', 'ii', norm)
    keys.add(r2)
    r3 = re.sub(r'\b3\b', 'iii', norm)
    keys.add(r3)

    # Hyphenated variants (e.g. "Jurbarkas-Karys" -> "jurbarkas karys")
    # Never strip hyphenated suffix when team is reserve/women so tags aren't lost
    if '-' in raw:
        parts = raw.split('-')
        keys.add(' '.join(parts).strip())
        keys.add(normalize_name(' '.join(parts).strip()))
        if not extract_reserve_tag(raw) and not has_women_marker(raw):
            p0 = parts[0].strip()
            if p0 and len(p0) >= 4:
                keys.add(p0)
                keys.add(normalize_name(p0))

    # Strip common club prefixes/suffixes (NEVER strip gender or reserve markers)
    tokens = norm.split()
    STOP_WORDS = {'bc', 'bk', 'sk', 'fc', 'ac', 'sc', 'club', 'basket', 'basketball'}
    cleaned_tokens = [w for w in tokens if w not in STOP_WORDS]
    if cleaned_tokens:
        keys.add(' '.join(cleaned_tokens))

    return keys


def load_sdi_index(custom_path=None):
    """
    Load Star Dependency Index (SDI) team records into a normalized lookup index.
    Exact team names take Pass-1 priority, and shortcuts preserve gender & reserve isolation.
    """
    sdi_path = custom_path or os.path.join(DATA_DIR, 'team_sdi.json')
    if not os.path.exists(sdi_path):
        alt_path = os.path.join(os.path.dirname(DATA_DIR), 'team_sdi.json')
        if os.path.exists(alt_path):
            sdi_path = alt_path
        else:
            return {}
    try:
        with open(sdi_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        index = {}
        teams = [
            t for t in data.get('teams', [])
            if (t.get('games_tracked') or 0) >= MIN_SDI_GAMES
        ]

        # Pass 1: Exact raw and normalized names ALWAYS take priority over variants/aliases
        for t in teams:
            t_name = t.get('team', '')
            if not t_name:
                continue
            raw_k = t_name.lower().strip()
            norm_k = normalize_name(t_name)
            if raw_k and raw_k not in index:
                index[raw_k] = t
            if norm_k and norm_k not in index:
                index[norm_k] = t

        # Pass 2: Register non-exact morphological variants
        for t in teams:
            t_name = t.get('team', '')
            if not t_name:
                continue
            for k in generate_team_keys(t_name):
                if k not in index:
                    index[k] = t

        # Index 2-word phrases (bigrams) only for non-reserve, non-women teams
        bigram_counts = Counter()
        for t in teams:
            t_name = t.get('team', '')
            if extract_reserve_tag(t_name) or has_women_marker(t_name):
                continue
            norm = normalize_name(t_name)
            words = norm.split()
            for i in range(len(words) - 1):
                bg = f"{words[i]} {words[i+1]}"
                bigram_counts[bg] += 1
        unique_bigrams = {bg for bg, count in bigram_counts.items() if count == 1}
        for t in teams:
            t_name = t.get('team', '')
            if extract_reserve_tag(t_name) or has_women_marker(t_name):
                continue
            norm = normalize_name(t_name)
            words = norm.split()
            for i in range(len(words) - 1):
                bg = f"{words[i]} {words[i+1]}"
                if bg in unique_bigrams and bg not in index:
                    index[bg] = t

        # Unique single words (>= 5 chars) — exclude reserve, women, and generic club prefixes
        word_counts = Counter()
        for t in teams:
            t_name = t.get('team', '')
            if extract_reserve_tag(t_name) or has_women_marker(t_name):
                continue
            norm = normalize_name(t_name)
            for w in norm.split():
                if len(w) >= 5 and w not in GENERIC_CLUB_WORDS and w not in RESERVE_TOKENS:
                    word_counts[w] += 1

        unique_words = {w for w, count in word_counts.items() if count == 1}
        for t in teams:
            t_name = t.get('team', '')
            if extract_reserve_tag(t_name) or has_women_marker(t_name):
                continue
            norm = normalize_name(t_name)
            for w in norm.split():
                if w in unique_words and w not in index:
                    index[w] = t

        # Inject alias mappings only when short_name is missing AND reserve/gender compatible
        alias_path = os.path.join(DATA_DIR, 'team_aliases.json')
        if os.path.exists(alias_path):
            try:
                alias_data = json.load(open(alias_path, 'r', encoding='utf-8'))
                for short_name, full_name in alias_data.get('aliases', {}).items():
                    norm_full = normalize_name(full_name)
                    if norm_full in index:
                        target_rec = index[norm_full]
                        if not _record_compatible(target_rec, short_name):
                            continue
                        norm_short = normalize_name(short_name)
                        if norm_short and norm_short not in index:
                            index[norm_short] = target_rec
                        for k in generate_team_keys(short_name):
                            if k != norm_short and k not in index:
                                index[k] = target_rec
            except Exception:
                pass

        return index
    except Exception:
        return {}


def get_sdi_record(team_name, sdi_index, is_women=None, is_ncaa=None):
    """
    Retrieve SDI record for a team using normalized variants, aliases, unique bigrams,
    or unique prefixes, while strictly enforcing gender, reserve/B-team, and NCAA boundaries.
    """
    if not team_name or not sdi_index:
        return None

    norm = normalize_name(team_name)

    # 0. Direct match on exact normalized name
    if norm in sdi_index and _record_compatible(sdi_index[norm], team_name, is_women=is_women, is_ncaa=is_ncaa):
        return sdi_index[norm]

    for k in generate_team_keys(team_name):
        if k in sdi_index:
            rec = sdi_index[k]
            if not _record_compatible(rec, team_name, is_women=is_women, is_ncaa=is_ncaa):
                continue
            rec_words = [w for w in normalize_name(rec.get("team", "")).split()
                         if w not in {'bc', 'bk', 'sk', 'fc', 'ac', 'sc', 'club', 'basket', 'basketball'}]
            if len(k.split()) == 1 and len(rec_words) > 1 and k != rec_words[0]:
                continue
            return rec

    # Try unique bigram (2-word) matching
    words = [w for w in norm.split() if w not in GENERIC_CLUB_WORDS]
    norm_words = norm.split()
    for i in range(len(norm_words) - 1):
        bg = f"{norm_words[i]} {norm_words[i+1]}"
        if bg in sdi_index and _record_compatible(sdi_index[bg], team_name, is_women=is_women, is_ncaa=is_ncaa):
            return sdi_index[bg]

    # Try unique prefix match — only when all matching candidates are compatible
    prefix = norm + ' '
    prefix_matches = {
        rec.get('team', ''): rec
        for k, rec in sdi_index.items()
        if k.startswith(prefix) and _record_compatible(rec, team_name, is_women=is_women, is_ncaa=is_ncaa)
    }
    if len(prefix_matches) == 1:
        return list(prefix_matches.values())[0]

    # Try unique significant word lookup ONLY if input has multiple non-generic words
    if len(norm_words) > 1 and len(words) >= 1:
        for w in words:
            if len(w) >= 5 and w not in RESERVE_TOKENS and w in sdi_index:
                rec = sdi_index[w]
                if not _record_compatible(rec, team_name, is_women=is_women, is_ncaa=is_ncaa):
                    continue
                rec_words = [x for x in normalize_name(rec.get("team", "")).split()
                             if x not in GENERIC_CLUB_WORDS and x not in RESERVE_TOKENS]
                if set(words) & set(rec_words):
                    return rec

    return None
