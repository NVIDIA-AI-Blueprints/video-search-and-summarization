# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Build a gallery color leg from the central clothing regions of person crops."""

import argparse
import json
from pathlib import Path

import cv2
import numpy as np

from semantic_retrieval import features

UPPER = frozenset("coat jacket shirt tshirt tanktop top sweater sweatshirt hoodie vest uniform apron polo".split())
LOWER = frozenset("shorts pants jeans leggings skirt".split())
FEET = frozenset("shoe sneaker sandal boot dressshoe heel sock".split())
ITEM_REGION = {label: index for index, labels in enumerate((UPPER, LOWER, FEET)) for label in labels}
COLORS = ("black", "white", "gray", "red", "orange", "yellow", "green", "teal", "blue", "navy",
          "purple", "pink", "brown", "tan", "beige", "maroon", "dark", "light")
COLOR_INDEX = {color: i for i, color in enumerate(COLORS)}
REGIONS = ((.22, .49), (.52, .77), (.83, .98))


def mask_colors(rgb):
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV).astype(np.float32)
    hue, sat, val = hsv[..., 0] * 2, hsv[..., 1] / 255, hsv[..., 2] / 255
    sat_mask = sat >= .26
    light = val > .65

    def between(start, end):
        return (hue >= start) & (hue < end)

    red = ((hue < 16) | (hue >= 344)) & sat_mask
    orange = between(16, 46) & sat_mask
    blue = between(184, 262) & sat_mask
    return np.stack((
        (val < .25), (sat < .24) & light, (sat < .26) & (val >= .25) & ~light,
        red & (val > .43), orange & (val >= .58), between(43, 71) & sat_mask & (val > .46),
        between(71, 163) & sat_mask, between(151, 194) & sat_mask,
        blue & (val >= .38), blue & (val < .46),
        between(254, 318) & sat_mask, between(305, 345) & (sat > .18) & (val > .55),
        between(12, 59) & sat_mask & (val < .63), between(15, 66) & (sat > .12) & (val > .50),
        between(17, 78) & (sat > .09) & (sat < .42) & (val > .61), red & (val < .51),
        val < .42, light,
    ), axis=-1)


def observations(path):
    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("Cannot read contact sheet")
    image = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
    height, width = image.shape[:2]
    samples = []
    for rows in np.array_split(image, 2, axis=0):
        for tile in np.array_split(rows, 2, axis=1):
            contrasts = (np.abs(tile.astype(np.int16) - 128) > 12).any(-1)
            y = np.flatnonzero(contrasts.sum(1) >= 4)
            x = np.flatnonzero(contrasts.sum(0) >= 4)
            if len(x) < 8 or len(y) < 18:
                continue
            crop = tile[y.min():y.max()+1, x.min():x.max()+1]
            h, w = crop.shape[:2]
            bands = []
            for y0, y1 in REGIONS:
                centers = crop[int(y0*h):max(int(y0*h)+1, int(y1*h)), int(.28*w):max(int(.28*w)+1, int(.72*w))]
                bands.append(mask_colors(centers).mean((0, 1)))
            samples.append(bands)
    return np.asarray(samples, np.float32).mean(0) if samples else np.zeros((len(REGIONS), len(COLORS)), np.float32)


class ColorIndex:
    def __init__(self, values, clips, nclips):
        self.values = values
        self.clips = clips
        self.nclips = nclips

    def score(self, text):
        _, tagged = features(text)
        evidence = {(ITEM_REGION[item], COLOR_INDEX[color]) for item, color in tagged
                    if item in ITEM_REGION and color in COLOR_INDEX}
        scores = np.zeros(self.nclips, dtype=np.float32)
        if evidence:
            regions, colors = zip(*sorted(evidence))
            candidates = np.log(.03 + self.values[:, regions, colors]).mean(1)
            scores.fill(np.log(.03))
            np.maximum.at(scores, self.clips, candidates)
        return scores


def main(args):
    run = args.run
    gallery = json.loads((run / "gallery/gallery.json").read_text())["clips"]
    people = run / "person-evidence"
    manifest = json.loads((people / "manifest.json").read_text())["people"]
    index = ColorIndex(np.stack([observations(people / row["image"]) for row in manifest]),
                       np.asarray([row["clip_index"] for row in manifest]), len(gallery))
    queries = json.loads((run / "queries.json").read_text())
    scores = np.stack([index.score(row["query"]) for row in queries])
    np.savez_compressed(args.out, query_ids=np.asarray([row["query_id"] for row in queries]),
                        clip_ids=np.asarray([clip["dataset_id"] for clip in gallery]), color_regions=scores)
    np.savez_compressed(run / "color-region-index.npz", values=index.values, clips=index.clips)
    print(json.dumps({"tracks": len(manifest), "queries_with_colours": int(np.sum(np.ptp(scores, axis=1) > 0))}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    main(parser.parse_args())
