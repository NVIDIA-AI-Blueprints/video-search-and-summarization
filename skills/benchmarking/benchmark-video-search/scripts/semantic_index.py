# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Build a query-independent, full-gallery caption index with a durable text cache."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time

import httpx
import numpy as np


ENDPOINT = "http://172.31.8.248:7777/rtvi-embed/v1/generate_text_embeddings"
MODEL = "cosmos_embed1_448p_lora8_vitlora20_2stage_6640iter_hf"
DIMENSION = 768
CROP_DATABASE = "person-annotations-video.sqlite"
CROP_INDEX = "crop-index-video.json"
CROP_TRANSPORT = "video_url-contact-sheet-v2"
DECODER = json.JSONDecoder()
FILLER = re.compile(
    r"\b(?:unknown|unclear|uncertain|indeterminate|not applicable|not (?:clearly |"
    r"discernibly )?(?:visible|identifiable|discernible|specified|determinable|shown)|"
    r"hard to (?:see|tell|determine)|cannot (?:see|tell|determine)|no significant change|"
    r"no (?:visible (?:change|movement)|movement or action|[a-z -]{2,25} visible))\b",
    re.I,
)
SPECULATIVE = re.compile(r"\b(?:possibly|probably|presumably|maybe|might be|could be|appears to be (?:a|an))\b", re.I)
DEMOGRAPHIC = re.compile(
    r"\b(?:(?:young|middle-aged|elderly|older) (?:adult|(?:wo)?man|person)|(?:light|dark|"
    r"fair|pale|medium|tan|olive|brown|black|white)[- ]skinned|(?:light|dark|fair|medium|"
    r"pale|tan|olive|brown|black|white) skin(?: tone)?|(?:male|female) (?:person|"
    r"individual|adult)|men|women|man|woman|boys?|girls?|males?|females?|adults?|teenagers?|child(?:ren)?)\b",
    re.I,
)
NON_HUMAN = re.compile(r"\b(?:male|female|adult|young adult)\s+(?:dogs?|cats?|monkeys?|birds?|animals?)\b", re.I)
CONTENT_KEYS = ("description", "action", "event", "type")
APPEARANCE_KEYS = (
    "appearance", "clothing", "footwear", "headwear", "accessories", "bags", "hair",
    "viewpoint", "orientation", "posture", "pose",
)
PERSON_ACTION_KEYS = ("actions", "action", "activities")
CROP_FIELDS = (
    "upper_clothing", "lower_clothing", "footwear", "headwear", "hair",
    "facial_features", "carried_items", "viewpoint", "posture",
)
NO_ATTRIBUTE = {"none", "no", "mixed", "n/a", "not worn", "not present"}


def read_only(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def skip_space(text, offset):
    return re.compile(r"\s*").match(text, offset).end()


def recover_fields(text):
    """Read completed top-level values and completed array elements, in order."""
    result = {}
    offset = skip_space(text, 1)
    while offset < len(text) and text[offset] == '"':
        try:
            key, offset = DECODER.raw_decode(text, offset)
            offset = skip_space(text, offset)
            if text[offset:offset + 1] != ":":
                break
            offset = skip_space(text, offset + 1)
            if text[offset:offset + 1] != "[":
                result[key], offset = DECODER.raw_decode(text, offset)
            else:
                offset = skip_space(text, offset + 1)
                result[key] = []
                while text[offset:offset + 1] != "]":
                    item, offset = DECODER.raw_decode(text, offset)
                    result[key].append(item)
                    offset = skip_space(text, offset)
                    if text[offset:offset + 1] == "]":
                        break
                    if text[offset:offset + 1] != ",":
                        return result
                    offset = skip_space(text, offset + 1)
                offset += 1
            offset = skip_space(text, offset)
            if text[offset:offset + 1] != ",":
                break
            offset = skip_space(text, offset + 1)
        except json.JSONDecodeError:
            break
    return result


def clean(text):
    pieces = re.split(r"(?<=[.!?;])\s+|\n+|,\s*", text)
    result = []
    for piece in pieces:
        if FILLER.search(piece):
            # Separate evidence before a trailing unknown attribute.
            piece = re.split(r"\s+(?:but|while|although|with)\s+", piece, maxsplit=1)[0]
            if FILLER.search(piece):
                continue
        # Keep supported text preceding a hedged attribute.
        piece = SPECULATIVE.split(piece, maxsplit=1)[0].strip(" .;,:")
        if len(piece) < 3 or not re.search(r"[A-Za-z]", piece):
            continue
        piece = NON_HUMAN.sub(lambda m: m[0].split()[-1], piece)
        result.append(DEMOGRAPHIC.sub("person", piece))
    return ". ".join(dict.fromkeys(result))


def content(value):
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, list):
        return join(content(item) for item in value)
    if isinstance(value, dict):
        # Use the first descriptive field available so type labels don't repeat.
        return next((text for key in CONTENT_KEYS if (text := content(value.get(key)))), "")
    return ""


def join(parts):
    return ". ".join(dict.fromkeys(part for part in parts if part))


def caption_documents(response, clip_index):
    start = response.find("{")
    if start < 0:
        # Some responses are plain observations. Preserve them as context
        # without inferring events or assigning mentions to individual people.
        value = clean(response)
        if value:
            return "prose_context", [{"clip": clip_index, "kind": "scene", "text": value}]
        return "unparsed", []
    text = response[start:]
    try:
        record, _ = DECODER.raw_decode(text)
        status = "json"
    except json.JSONDecodeError:
        record = recover_fields(text)
        status = "partial_json" if record else "unparsed"
    documents = []
    for kind, key in (("scene", "scene"), ("event", "events")):
        value = content(record.get(key))
        if value:
            documents.append({"clip": clip_index, "kind": kind, "text": value})
    people = record.get("people", [])
    if isinstance(people, dict):
        people = [people]
    if not isinstance(people, list):
        return status, documents
    for person in people:
        if not isinstance(person, dict):
            continue
        appearance = join(content(person.get(key)) for key in APPEARANCE_KEYS)
        action = join(content(person.get(key)) for key in PERSON_ACTION_KEYS)
        if appearance or action:
            documents.append({
                "clip": clip_index, "kind": "person", "text": join((appearance, action)),
                "appearance": appearance, "action": action,
            })
    return status, documents


def crop_document(response, clip_index):
    start = response.find("{")
    if start < 0:
        return "unparsed", None
    text = response[start:]
    try:
        record, _ = DECODER.raw_decode(text)
        status = "json"
    except json.JSONDecodeError:
        record = recover_fields(text)
        status = "partial_json" if record else "unparsed"
    fields = []
    for key in CROP_FIELDS:
        value = content(record.get(key))
        if not value or value.lower() in NO_ATTRIBUTE:
            continue
        if key == "viewpoint" and value.lower() in {"front", "back", "side", "rear"}:
            value += " view"
        fields.append(value)
    appearance = join(fields)
    if not appearance:
        return status, None
    return status, {
        "clip": clip_index, "kind": "crop", "text": appearance, "appearance": appearance,
        "action": content(record.get("posture")),
    }


def update_cache(client, db, texts, batch_size):
    existing = {row[0] for row in db.execute("SELECT content_hash FROM documents WHERE model=?", (MODEL,))}
    pending = [text for text in dict.fromkeys(texts) if digest(text) not in existing]
    for offset in range(0, len(pending), batch_size):
        batch = pending[offset:offset + batch_size]
        embedded_singly = False
        for attempt in range(4):
            try:
                started = time.perf_counter()
                response = client.post(ENDPOINT, json={"text_input": batch, "model": MODEL})
                response.raise_for_status()
                results = response.json()["data"]
                if len(results) != len(batch):
                    raise ValueError(f"Expected {len(batch)} text embeddings, received {len(results)}")
                if all("index" in item for item in results):
                    results.sort(key=lambda item: item["index"])
                    if [item["index"] for item in results] != list(range(len(batch))):
                        raise ValueError("Invalid embedding indices")
                vectors = np.array([item["embeddings"] for item in results], dtype="<f4")
                if vectors.shape != (len(batch), DIMENSION) or not np.isfinite(vectors).all():
                    raise ValueError("Invalid caption embedding vectors")
                norms = np.linalg.norm(vectors, axis=1)
                if (norms <= 0).any():
                    raise ValueError("Zero caption embedding vector")
                vectors /= norms[:, None]
                seconds = time.perf_counter() - started
                break
            except httpx.HTTPStatusError as error:
                code = error.response.status_code
                if len(batch) > 1 and (code in {400, 413, 422} or (code >= 500 and attempt == 2)):
                    update_cache(client, db, batch, max(1, len(batch) // 2))
                    embedded_singly = True
                    break
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)
            except (httpx.RequestError, ValueError, KeyError):
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)
        if embedded_singly:
            continue
        with db:
            db.executemany(
                "INSERT OR IGNORE INTO documents VALUES (?, ?, ?, ?, ?)",
                ((MODEL, digest(text), text, vector.tobytes(), seconds / len(batch))
                 for text, vector in zip(batch, vectors, strict=True)),
            )


def write_json(path, data):
    staging = path.with_suffix(path.suffix + ".tmp")
    staging.write_text(json.dumps(data, indent=2) + "\n")
    staging.replace(path)


def publish_documents(path, gallery_hash, documents):
    rows = [
        {"clip_index": doc["clip"], "kind": doc["kind"], "text": doc["text"],
         **{field: doc[field] for field in ("appearance", "action") if field in doc}}
        for doc in documents
    ]
    write_json(path, {"gallery_sha256": gallery_hash, "documents": rows})


def setup_cache(cache):
    cache.execute(
        "CREATE TABLE IF NOT EXISTS documents (model TEXT, content_hash TEXT, text TEXT, "
        "vector BLOB, amortized_ingestion_seconds REAL, PRIMARY KEY(model, content_hash))"
    )


def embedding_chunks(text):
    """Bound text inputs to the encoder while preserving the full lexical record."""
    if len(text) <= 720 and len(text.split()) <= 110:
        yield text
        return
    chunk, length = [], 0
    for word in text.split():
        if chunk and (length + len(word) + 1 > 720 or len(chunk) >= 110):
            yield " ".join(chunk)
            chunk, length = [], 0
        chunk.append(word)
        length += len(word) + 1
    if chunk:
        yield " ".join(chunk)


def cache_documents(client, cache, documents, batch_size):
    texts = {}
    for document in documents:
        hashes = []
        for chunk in embedding_chunks(document["text"]):
            key = digest(chunk)
            texts[key] = chunk
            hashes.append(key)
        document["embedding_hashes"] = hashes
    update_cache(client, cache, texts.values(), batch_size)
    return len(texts)


def build_crops(run, batch_size, allow_partial):
    out = run / "semantic-index"
    out.mkdir(exist_ok=True)
    gallery_raw = (run / "gallery" / "gallery.json").read_bytes()
    gallery = json.loads(gallery_raw)["clips"]
    people = json.loads((run / "person-evidence" / "manifest.json").read_text())["people"]
    expected = {item["image"]: (item["clip_index"], str(item["track_id"])) for item in people}
    if len(expected) != len(people):
        raise ValueError("Duplicate images in person evidence manifest")
    with closing(read_only(run / CROP_DATABASE)) as annotations:
        rows = list(annotations.execute(
            "SELECT image,clip_index,track_id,response,seconds,image_sha256,prompt_sha256,"
            "media_sha256,transport FROM people "
            "ORDER BY clip_index,track_id,image"
        ))
    if not rows:
        raise ValueError("Video crop collection is empty")
    if len(rows) != len(expected) and not allow_partial:
        raise ValueError(f"Video crop collection incomplete ({len(rows)}/{len(expected)})")
    documents, sources = [], []
    for image, clip, track, response, seconds, image_hash, prompt_hash, media_hash, transport in rows:
        if not 0 <= clip < len(gallery) or expected.get(image) != (clip, str(track)):
            raise ValueError("Crop database and evidence manifest differ")
        if transport != CROP_TRANSPORT or not re.fullmatch(r"[0-9a-f]{64}", media_hash or ""):
            raise ValueError(f"Missing or incompatible video crop provenance for clip {clip}, track {track}")
        status, document = crop_document(response, clip)
        if document:
            documents.append(document)
        sources.append({
            "clip": clip, "track": str(track), "image_sha256": image_hash, "response_sha256": digest(response),
            "prompt_sha256": prompt_hash, "media_sha256": media_hash,
            "captioning_seconds": seconds, "parse": status,
        })
    with (closing(sqlite3.connect(out / "caption-embeddings.sqlite")) as cache,
          httpx.Client(timeout=90) as client):
        setup_cache(cache)
        unique_embeddings = cache_documents(client, cache, documents, batch_size)
    manifest = {
        "gallery_sha256": hashlib.sha256(gallery_raw).hexdigest(),
        "source_database": CROP_DATABASE, "transport": CROP_TRANSPORT,
        "expected_annotations": len(expected), "annotation_rows": len(rows),
        "clips_with_documents": len({doc["clip"] for doc in documents}),
        "parsed_rows": Counter(source["parse"] for source in sources),
        "document_count": len(documents),
        "unique_embedding_chunks": unique_embeddings,
        "model": MODEL, "endpoint": ENDPOINT, "sources": sources, "documents": documents,
    }
    write_json(out / CROP_INDEX, manifest)
    if len(rows) == len(expected):
        publish_documents(out / "crop-documents-video.json", manifest["gallery_sha256"], documents)
    print(json.dumps({key: value for key, value in manifest.items()
                      if key not in {"sources", "documents"}}), flush=True)


def build(run, watch, batch_size):
    out = run / "semantic-index"
    out.mkdir(exist_ok=True)
    gallery_path = run / "gallery" / "gallery.json"
    gallery_raw = gallery_path.read_bytes()
    gallery = json.loads(gallery_raw)["clips"]
    with (closing(read_only(run / "semantic-gallery.sqlite")) as captions,
          closing(sqlite3.connect(out / "caption-embeddings.sqlite")) as cache,
          httpx.Client(timeout=90) as client):
        setup_cache(cache)
        seen = None
        while True:
            rows = list(captions.execute(
                "SELECT clip_index,video_sha256,response,seconds,prompt_sha256 FROM captions ORDER BY clip_index"
            ))
            if rows != seen:
                seen = rows
                documents = []
                sources = []
                for index, video_hash, response, seconds, prompt_hash in rows:
                    if not 0 <= index < len(gallery):
                        raise ValueError(f"Unexpected caption clip index {index}")
                    status, clip_documents = caption_documents(response, index)
                    documents.extend(clip_documents)
                    sources.append({
                        "clip": index, "video_sha256": video_hash, "response_sha256": digest(response),
                        "prompt_sha256": prompt_hash, "captioning_seconds": seconds, "parse": status,
                    })
                unique_embeddings = cache_documents(client, cache, documents, batch_size)
                manifest = {
                    "gallery_sha256": hashlib.sha256(gallery_raw).hexdigest(),
                    "expected_clips": len(gallery), "caption_rows": len(rows),
                    "parsed_rows": Counter(source["parse"] for source in sources),
                    "documents_by_kind": Counter(doc["kind"] for doc in documents),
                    "clips_by_kind": {
                        kind: len({doc["clip"] for doc in documents if doc["kind"] == kind})
                        for kind in ("scene", "event", "person")
                    },
                    "clips_with_documents": len({doc["clip"] for doc in documents}),
                    "clips_with_person_appearance": len({
                        doc["clip"] for doc in documents if doc.get("appearance")
                    }),
                    "unique_embedding_chunks": unique_embeddings,
                    "model": MODEL, "endpoint": ENDPOINT, "sources": sources, "documents": documents,
                }
                write_json(out / "caption-index.json", manifest)
                if len(rows) == len(gallery):
                    publish_documents(out / "caption-documents.json", manifest["gallery_sha256"], documents)
                print(json.dumps({key: value for key, value in manifest.items()
                                  if key not in {"sources", "documents"}}), flush=True)
            if not watch or len(rows) == len(gallery):
                return
            time.sleep(20)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--watch", action="store_true", help="Checkpoint new captions until the gallery is complete")
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--crops", action="store_true", help="Build the separate same-track crop index")
    parser.add_argument("--allow-partial-crops", action="store_true", help="Build an explicitly partial crop pilot")
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size must be positive")
    if args.crops:
        build_crops(args.run, args.batch_size, args.allow_partial_crops)
    else:
        build(args.run, args.watch, args.batch_size)
