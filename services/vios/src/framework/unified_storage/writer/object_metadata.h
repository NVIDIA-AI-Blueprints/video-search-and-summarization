/*
 * SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#pragma once

// Helpers that turn recording attributes into S3 object user metadata (x-amz-meta-*) and object tags.
// Header-only and free of SDK dependencies so they can be unit tested on their own.

#include <cstdint>
#include <cstdio>
#include <ctime>
#include <functional>
#include <map>
#include <string>
#include <string_view>

namespace nv_vms
{

// Key -> value; keys are given without the "x-amz-meta-" prefix.
using ObjectMetadata = std::map<std::string, std::string, std::less<>>;

namespace object_metadata
{

// S3 limits: user-defined metadata is at most 2 KB per object (sum of key and value bytes);
// an object has at most 10 tags, tag keys up to 128 and tag values up to 256 characters.
constexpr std::string_view USER_METADATA_PREFIX = "x-amz-meta-";
constexpr size_t MAX_USER_METADATA_BYTES = 2048;
constexpr size_t MAX_METADATA_VALUE_BYTES = 256;
constexpr size_t MAX_TAGS = 10;
constexpr size_t MAX_TAG_KEY_LENGTH = 128;
constexpr size_t MAX_TAG_VALUE_LENGTH = 256;

// Metadata keys written by the recorder (x-amz-meta-<key>). No key may be another key followed by '-' (see
// buildUserMetadata).
constexpr std::string_view SENSOR_NAME = "sensor-name";
constexpr std::string_view SENSOR_ID = "sensor-id";
constexpr std::string_view STREAM_ID = "stream-id";
constexpr std::string_view START_TIME = "start-time";
constexpr std::string_view START_EPOCH_MS = "start-epoch-ms";
constexpr std::string_view RESOLUTION = "resolution";
constexpr std::string_view CODEC = "codec";
constexpr std::string_view VIOS_VERSION = "vios-version";
// Tag keys written when a recording completes (the end time is unknown when the upload starts).
constexpr std::string_view END_TIME = "end-time";
constexpr std::string_view END_EPOCH_MS = "end-epoch-ms";

// Lower-case, [a-z0-9-] only; any other character becomes '-'.
inline std::string sanitizeKey(std::string_view key)
{
    std::string out;
    out.reserve(key.size());
    for (const char c : key)
    {
        if (c >= 'A' && c <= 'Z')
        {
            out.push_back(static_cast<char>(c - 'A' + 'a'));
        }
        else if ((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '-')
        {
            out.push_back(c);
        }
        else
        {
            out.push_back('-');
        }
    }
    return out;
}

// HTTP-header-safe value: whitespace runs collapse to one space and are trimmed (servers and SigV4 canonicalise
// header values that way, so anything else risks a signature mismatch); '%' and every byte outside printable
// ASCII (control characters, UTF-8 sequences) are percent-encoded, so the value decodes back with any URL
// decoder. The result is cut to max_bytes without splitting an escape.
inline std::string encodeValue(std::string_view value, size_t max_bytes = MAX_METADATA_VALUE_BYTES)
{
    static constexpr char HEX[] = "0123456789ABCDEF";
    std::string out;
    out.reserve(value.size());
    bool pending_space = false;
    for (const char ch : value)
    {
        const auto c = static_cast<unsigned char>(ch);
        if (c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == '\v' || c == '\f')
        {
            pending_space = !out.empty();
            continue;
        }
        std::string piece;
        if (c > 0x20 && c < 0x7F && c != '%')
        {
            piece.assign(1, static_cast<char>(c));
        }
        else
        {
            piece = {'%', HEX[c >> 4], HEX[c & 0x0F]};
        }
        const size_t needed = piece.size() + (pending_space ? 1 : 0);
        if (out.size() + needed > max_bytes)
        {
            break;
        }
        if (pending_space)
        {
            out.push_back(' ');
            pending_space = false;
        }
        out += piece;
    }
    return out;
}

// True when `key` is `other` followed by '-' (e.g. "start-time-ms" and "start-time"). minio-cpp 0.3.0 sorts the
// SigV4 canonical headers as whole "name:value" lines, and '-' sorts before ':', so such a pair is canonicalised in
// the wrong order and the store rejects the request signature (403).
inline bool extendsKeyWithDash(std::string_view key, std::string_view other)
{
    return key.size() > other.size() && key.compare(0, other.size(), other) == 0 && key[other.size()] == '-';
}

// Sanitised user metadata, keys without prefix. Entries whose key or value is empty after sanitising are dropped,
// and so is any entry whose key extends another kept key with '-' (see extendsKeyWithDash) or that would take the
// total (prefixed key bytes + value bytes) over max_total_bytes.
inline ObjectMetadata buildUserMetadata(const ObjectMetadata& metadata,
                                        size_t max_total_bytes = MAX_USER_METADATA_BYTES)
{
    ObjectMetadata out;
    size_t total = 0;
    for (const auto& [raw_key, raw_value] : metadata)
    {
        std::string key = sanitizeKey(raw_key);
        std::string value = encodeValue(raw_value);
        if (key.empty() || value.empty())
        {
            continue;
        }
        bool collides = false;
        for (const auto& [kept, unused] : out)
        {
            (void)unused;
            if (extendsKeyWithDash(key, kept) || extendsKeyWithDash(kept, key))
            {
                collides = true;
                break;
            }
        }
        if (collides)
        {
            continue;
        }
        const size_t entry_bytes = USER_METADATA_PREFIX.size() + key.size() + value.size();
        if (total + entry_bytes > max_total_bytes)
        {
            continue;
        }
        total += entry_bytes;
        out[std::move(key)] = std::move(value);
    }
    return out;
}

// S3 tag characters: letters, digits, space and + - = . _ : / @. Any other character becomes '_'; keys and values
// are cut to their maximum length and at most MAX_TAGS tags are kept.
inline std::string sanitizeTagText(std::string_view text, size_t max_length)
{
    std::string out;
    for (const char c : text.substr(0, max_length))
    {
        const bool allowed = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
                             c == ' ' || c == '+' || c == '-' || c == '=' || c == '.' || c == '_' || c == ':' ||
                             c == '/' || c == '@';
        out.push_back(allowed ? c : '_');
    }
    return out;
}

inline std::map<std::string, std::string> buildTags(const ObjectMetadata& tags)
{
    std::map<std::string, std::string> out;
    for (const auto& [raw_key, raw_value] : tags)
    {
        if (out.size() >= MAX_TAGS)
        {
            break;
        }
        std::string key = sanitizeTagText(raw_key, MAX_TAG_KEY_LENGTH);
        if (key.empty())
        {
            continue;
        }
        out[std::move(key)] = sanitizeTagText(raw_value, MAX_TAG_VALUE_LENGTH);
    }
    return out;
}

// Value for sensor-name: the parent sensor's name, so every stream of one camera (an ONVIF secondary profile, a
// stream registered under an id) carries the same value; the stream's own name only when the sensor's name is
// unknown or blank.
inline std::string chooseSensorName(std::string_view sensor_name, std::string_view stream_name)
{
    return std::string(encodeValue(sensor_name).empty() ? stream_name : sensor_name);
}

// End of a recording for the end tags: the timestamp of the last video frame written to it. 0 (no end tags) when no
// frame was written or that timestamp precedes the recording's start.
inline int64_t recordingEndMs(int64_t last_written_ms, int64_t start_ms)
{
    return (last_written_ms > 0 && last_written_ms >= start_ms) ? last_written_ms : 0;
}

// Epoch milliseconds -> ISO-8601 UTC with milliseconds, e.g. 2026-12-07T08:44:00.123Z. Empty if out of range.
inline std::string formatIso8601Utc(int64_t epoch_ms)
{
    if (epoch_ms < 0)
    {
        return "";
    }
    const std::time_t secs = static_cast<std::time_t>(epoch_ms / 1000);
    std::tm tm_utc{};
    if (gmtime_r(&secs, &tm_utc) == nullptr)
    {
        return "";
    }
    char date[32] = {0};
    if (std::strftime(date, sizeof(date), "%Y-%m-%dT%H:%M:%S", &tm_utc) == 0)
    {
        return "";
    }
    char millis[8] = {0};
    std::snprintf(millis, sizeof(millis), ".%03dZ", static_cast<int>(epoch_ms % 1000));
    return std::string(date) + millis;
}

} // namespace object_metadata
} // namespace nv_vms
