# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Score every clip using query text and its original Cosmos text embedding."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
import json
import re

import numpy as np

from semantic_index import CROP_DATABASE, CROP_INDEX, CROP_TRANSPORT, DIMENSION, MODEL, read_only


WORD = re.compile(r"[a-z]+")
PHRASES = {
    "tee shirt": "tshirt", "t shirt": "tshirt", "tee shirts": "tshirt", "t shirts": "tshirt",
    "flip flops": "sandal", "flip flop": "sandal", "dress shoes": "dressshoe",
    "dress shoe": "dressshoe", "high heels": "heel", "high heel": "heel",
    "hard hats": "helmet", "hard hat": "helmet", "baseball cap": "cap",
    "tank top": "tanktop", "sleeveless top": "tanktop", "short sleeved": "shortsleeve",
    "short sleeve": "shortsleeve", "long sleeved": "longsleeve", "long sleeve": "longsleeve",
    "high viz": "vest", "high visibility vest": "vest",
    "back pack": "backpack", "hand bag": "handbag", "eye glasses": "glasses",
    "cross body bag": "handbag", "sling bag": "handbag",
    "front view": "frontview", "side view": "sideview", "back view": "backview",
    "rear view": "backview", "side profile": "sideview", "from the front": "frontview",
    "from the side": "sideview", "from the back": "backview", "from behind": "backview",
    "facing the camera": "frontview", "facing away from the camera": "backview",
    "lying down": "lie", "sitting down": "sit", "standing up": "stand",
    "on the phone": "phone", "cell phone": "phone", "smart phone": "phone",
    "parking lot": "parkinglot", "car park": "parkinglot", "motor bike": "motorbike",
    "gas station": "gasstation", "petrol station": "gasstation",
    "pallet jack": "palletjack", "roll up door": "shutter",
}
PHRASE_PATTERN = re.compile(r"\b(?:" + "|".join(
    re.escape(phrase) for phrase in sorted(PHRASES, key=len, reverse=True)
) + r")\b")
COLORS = frozenset(
    "black white gray blue red green brown tan beige yellow orange purple pink navy teal maroon "
    "silver khaki gold light dark".split()
)
ITEMS = frozenset(
    "coat jacket shirt tshirt tanktop top shorts pants jeans leggings skirt dress sweater sweatshirt "
    "hoodie overalls vest uniform robe apron polo shoe sneaker sandal boot dressshoe heel sock "
    "hat cap helmet glasses sunglasses mask scarf glove bag backpack handbag suitcase briefcase "
    "clipboard umbrella cane phone lanyard badge shortsleeve longsleeve".split()
)
VIEWS = frozenset(("frontview", "sideview", "backview"))
SIMPLE_ACTIONS = frozenset(
    "walk stand sit run lie carry hold read eat drink talk look push pull reach gesture crouch "
    "kneel phone jog ride bend wait turn climb jump enter leave".split()
)
STOP = frozenset(
    "a an the there this these those some other one each two three is are was were be being been "
    "of in on at to for from onto that as by with and or while their its his her it them he she they "
    "person people individual subject man woman men women adult child seen shown appears wearing "
    "wear dressed visible frame video clip view scene during throughout remains still sequence "
    "moves movement slightly later initially toward towards across then within camera".split()
)
SYNONYMS = {}
for canonical, variants in {
    "gray": "grey grayish greyish", "dark": "darker", "light": "lighter",
    "black": "blackish", "white": "whitish", "blue": "bluish", "tan": "tanned",
    "tshirt": "tshirts tee tees", "tanktop": "tanktops", "pants": "pant trousers trouser slacks bottoms",
    "jeans": "denim jean", "shorts": "shortpants", "sneaker": "sneakers trainer trainers",
    "sandal": "sandals flipflop flipflops slippers slipper", "sweater": "jumper jumpers pullover pullovers",
    "hoodie": "hoodies hooded", "handbag": "handbags purse purses", "backpack": "backpacks rucksack rucksacks",
    "suitcase": "suitcases luggage", "glasses": "eyeglasses spectacles", "scarf": "scarves scarfs",
    "jacket": "jackets blazer blazers", "phone": "phones cellphone mobile",
    "stand": "stands standing stood", "sit": "sits sitting seated sat",
    "lie": "lies lying lay laying laid", "walk": "walks walking walked",
    "run": "runs running ran sprint sprints sprinting", "jog": "jogs jogging",
    "carry": "carries carrying carried", "hold": "holds holding held",
    "read": "reads reading", "talk": "talks talking conversation conversations converse converses conversing",
    "look": "looks looking", "eat": "eats eating",
    "drink": "drinks drinking", "reach": "reaches reaching", "push": "pushes pushing pushed",
    "pull": "pulls pulling pulled", "ride": "rides riding rode", "enter": "enters entering entered",
    "leave": "leaves leaving exits exit exiting exited", "fall": "falls falling fell fallen",
    "drop": "drops dropped dropping", "throw": "throws throwing threw thrown",
    "drive": "drives driving drove driven", "move": "moving moved",
    "collide": "collides collided collision collisions colliding crash crashes crashing crashed",
    "hit": "hits hitting struck strike strikes striking", "fight": "fights fighting fought scuffle",
    "burn": "burns burning burned ablaze", "smoke": "smokes smoking",
    "leak": "leaks leaking leaked", "forklift": "forklifts", "box": "boxes cartons carton",
    "car": "cars automobile automobiles", "truck": "trucks lorry lorries",
    "road": "roads street streets roadway", "bush": "bushes shrub shrubs",
    "yellow": "yellowish", "crouch": "crouches crouching", "kneel": "kneels kneeling",
}.items():
    SYNONYMS.update(dict.fromkeys(variants.split(), canonical))

POSITIONAL = re.compile(r"[.!?;,:]|\n")
# Keep color phrases local to a clause and to the immediately following garment.
COLOR_MODIFIERS = frozenset(("colored", "colour", "color", "and", "with", "striped", "checkered", "plaid",
                             "shortsleeve", "longsleeve", "sleeveless"))
RELATED_ITEMS = {
    "shirt": ("tshirt", "top", "polo"), "top": ("shirt", "tshirt", "tanktop", "polo"),
    "tshirt": ("shirt", "top"), "pants": ("jeans", "leggings"), "jeans": ("pants",),
    "shoe": ("sneaker", "dressshoe", "boot", "sandal", "heel"), "sneaker": ("shoe",),
    "dressshoe": ("shoe",), "bag": ("backpack", "handbag"), "backpack": ("bag",),
    "handbag": ("bag",), "coat": ("jacket",), "jacket": ("coat",),
    "hat": ("cap", "helmet"), "cap": ("hat",),
}


def canonical(word):
    if word in SYNONYMS:
        return SYNONYMS[word]
    if word.endswith("s") and word[:-1] in ITEMS | SIMPLE_ACTIONS:
        return word[:-1]
    if word.endswith("ing") and word[:-3] in SIMPLE_ACTIONS:
        return word[:-3]
    if word.endswith("ing") and word[:-3] + "e" in SIMPLE_ACTIONS:
        return word[:-3] + "e"
    if word.endswith("ed") and word[:-2] in SIMPLE_ACTIONS:
        return word[:-2]
    return word


def clauses(text):
    text = text.lower().replace("’", "'")
    for clause in POSITIONAL.split(text):
        clause = re.sub(r"[-–—/]", " ", clause)
        clause = PHRASE_PATTERN.sub(lambda match: PHRASES[match[0]], clause)
        tokens = [canonical(word) for word in WORD.findall(clause)]
        if tokens:
            yield tokens


def features(text):
    linear = []
    tagged = set()
    for clause in clauses(text):
        linear.extend(word for word in clause if word not in STOP)
        last_item = -100
        last_colors = set()
        for i, word in enumerate(clause):
            if word in VIEWS:
                tagged.add((word, ""))
            if word not in ITEMS:
                continue
            colors = set()
            for previous in reversed(clause[max(0, last_item + 1, i - 6):i]):
                if previous in COLORS:
                    colors.add(previous)
                elif previous not in COLOR_MODIFIERS:
                    break
            if colors & {"light", "dark"} and colors - {"light", "dark"}:
                colors -= {"light", "dark"}
            if not colors and i == last_item + 2 and clause[i - 1] == "and":
                colors = last_colors
            tagged.update((word, color) for color in colors or ("",))
            last_item, last_colors = i, colors
    return linear, tagged


def lexical_terms(text):
    words, tagged = features(text)
    return (words, [f"{a}_{b}" for a, b in zip(words, words[1:]) if a != b],
            [item + ":" + color for item, color in sorted(tagged) if color])


class BM25:
    def __init__(self, documents):
        self.n = len(documents)
        self.postings = {}
        if not documents:
            return
        channels = list(zip(*(lexical_terms(text) for text in documents), strict=True))
        for terms, weight in zip(channels, (1.0, .34, 1.35), strict=True):
            posting = defaultdict(list)
            lengths = np.array([len(row) for row in terms])
            normalizers = 1.25 * (.25 + .75 * lengths / max(float(lengths.mean()), 1))
            for i, row in enumerate(terms):
                for token, freq in Counter(row).items():
                    posting[token].append((i, 2.25 * freq / (freq + normalizers[i])))
            for token, column in posting.items():
                indices, tf = zip(*column, strict=True)
                idf = np.log1p((self.n - len(indices) + .5) / (len(indices) + .5))
                self.postings[token] = np.asarray(indices), np.asarray(tf, dtype=np.float32) * (weight * idf)

    def score(self, query):
        scores = np.zeros((len(query), self.n), dtype=np.float32)
        for row, text in zip(scores, query, strict=True):
            for token in dict.fromkeys(term for group in lexical_terms(text) for term in group):
                if token in self.postings:
                    indices, weights = self.postings[token]
                    row[indices] += weights
        return scores


def pool_max(scores, clips, total, missing):
    pooled = np.full((len(scores), total), missing, dtype=np.float32)
    np.maximum.at(pooled.T, clips, scores.T)
    return pooled


def minmax(scores):
    return (scores - scores.min(axis=1, keepdims=True)) / np.ptp(scores, axis=1, keepdims=True).clip(1e-6)


def weight_phrase(phrase, person):
    item, color = phrase
    if color and (item, color) in person:
        return 1.
    items = {key for key, _ in person}
    if not color and item in items:
        return 1.
    alternatives = set(RELATED_ITEMS.get(item, ()))
    if color and any((other, color) in person for other in alternatives):
        return .68
    if color and item in items:
        return .16  # A garment match alone says little about the requested color.
    if not color and items & alternatives:
        return .60
    return 0.


class PersonConjunction:
    def __init__(self, documents):
        self.appearance = [features(doc["appearance"])[1] for doc in documents]
        self.actions = [set(features(doc["action"])[0]) & SIMPLE_ACTIONS for doc in documents]
        self.cache = {}

    def match(self, phrase):
        if phrase not in self.cache:
            self.cache[phrase] = np.array(
                [weight_phrase(phrase, attr) for attr in self.appearance], dtype=np.float32
            )
        return self.cache[phrase]

    def score(self, queries):
        scores = np.zeros((len(queries), len(self.appearance)), dtype=np.float32)
        applied = np.zeros(len(queries), dtype=bool)
        for i, query in enumerate(queries):
            words, phrases = features(query)
            if not phrases:
                continue
            applied[i] = True
            # A simple action can strengthen a matched person. No independent
            # appearance or action is borrowed from another person in a clip.
            values = np.stack([self.match(phrase) for phrase in sorted(phrases)])
            balanced = (np.exp(np.log(.08 + .92 * values).mean(axis=0)) - .08) / .92
            actions = set(words) & SIMPLE_ACTIONS
            if actions:
                action_support = np.array([len(actions & observed) / len(actions) for observed in self.actions])
                balanced *= .8 + .2 * action_support
            scores[i] = balanced
        return scores, applied


def query_features(queries):
    """Query-only routing signals. Longer location/event context stays visible."""
    signals = []
    for query in queries:
        words, phrases = features(query)
        coverage = COLORS | ITEMS | SIMPLE_ACTIONS | VIEWS | {
            "object", "hair", "bald", "sleeveless", "striped", "plaid", "checkered",
            "standing", "walking", "stationary", "short", "long", "wears",
        }
        residual = set(words) - coverage
        signals.append([bool(phrases), len(words), len(residual), bool(set(words) & SIMPLE_ACTIONS)])
    return np.asarray(signals, dtype=np.int16)


class SemanticRetriever:
    def __init__(self, directory, *, include_crops=False, allow_partial_crops=False):
        manifest = json.loads((directory / "caption-index.json").read_text())
        if manifest["model"] != MODEL:
            raise ValueError("Caption index embedding model differs from query model")
        self.clip_count = manifest["expected_clips"]
        documents = manifest["documents"]
        if include_crops:
            crops = json.loads((directory / CROP_INDEX).read_text())
            if crops.get("source_database") != CROP_DATABASE or crops.get("transport") != CROP_TRANSPORT:
                raise ValueError("Crop index requires the video contact-sheet transport")
            if not allow_partial_crops and crops["annotation_rows"] != crops["expected_annotations"]:
                raise ValueError("Crop index is incomplete")
            if manifest["gallery_sha256"] != crops["gallery_sha256"] or crops["model"] != MODEL:
                raise ValueError("Crop and caption gallery or model manifests differ")
            documents = documents + crops["documents"]
        with closing(read_only(directory / "caption-embeddings.sqlite")) as cache:
            vectors = {key: np.frombuffer(vector, dtype="<f4") for key, vector in
                       cache.execute("SELECT content_hash,vector FROM documents WHERE model=?", (MODEL,))}
        self.channels = {}
        for kind in ("scene", "event", "person", "crop"):
            items = [doc for doc in documents if doc["kind"] == kind]
            if not items:
                continue
            chunks = [
                (index, doc["clip"], key)
                for index, doc in enumerate(items) for key in doc["embedding_hashes"]
            ]
            self.channels[kind] = (
                np.array([doc["clip"] for doc in items], dtype=np.intp),
                np.array([index for index, _, _ in chunks], dtype=np.intp),
                np.array([clip for _, clip, _ in chunks], dtype=np.intp),
                np.stack([vectors[key] for _, _, key in chunks]).T.copy(),
                BM25([doc["text"] for doc in items]),
                PersonConjunction(items) if kind in {"person", "crop"} else None,
            )

    def score(self, query_texts, query_vectors):
        vectors = np.asarray(query_vectors, dtype=np.float32)
        if vectors.shape != (len(query_texts), DIMENSION):
            raise ValueError("Query vectors must match the indexed embedding model and query count")
        norms = np.linalg.norm(vectors, axis=1)
        if not np.isfinite(vectors).all() or (norms <= 0).any():
            raise ValueError("Invalid query vector")
        vectors = vectors / norms[:, None]
        result = {}
        for kind, (clips, dense_rows, dense_clips, documents, lexical, conjunction) in self.channels.items():
            dense_scores = vectors @ documents
            lexical_scores = lexical.score(query_texts)
            result[f"dense_{kind}"] = pool_max(dense_scores, dense_clips, self.clip_count, -np.inf)
            result[f"bm25_{kind}"] = pool_max(lexical_scores, clips, self.clip_count, 0)
            if conjunction is not None:
                person_dense = pool_max(dense_scores, dense_rows, len(clips), -np.inf)
                hybrid = .45 * minmax(person_dense) + .55 * minmax(lexical_scores)
                result[f"hybrid_{kind}"] = pool_max(hybrid, clips, self.clip_count, 0)
                scores, _ = conjunction.score(query_texts)
                result[f"same_person_{kind}"] = pool_max(scores, clips, self.clip_count, 0)
                support = scores * (.75 + .25 * hybrid)
                result[f"hybrid_conjunction_{kind}"] = pool_max(support, clips, self.clip_count, 0)
        return result
