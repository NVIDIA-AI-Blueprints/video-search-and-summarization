# Streaming Compose Deployments

Run commands from `services/rtvi/rt-vlm/docker`. These recipes require Linux,
Docker Compose with GPU support, NVIDIA Container Toolkit, registry access,
and an RT-VLM image built from this branch. RTVI in OpenAI-compatible mode and
NIM can use the same GPU:
RTVI performs video decoding/preprocessing, while NIM loads the inference model.
Set `NVIDIA_VISIBLE_DEVICES=0` in both environment files for GPU 0. Leave memory
headroom for RTVI; NIM's default `NIM_GPU_MEMORY_UTILIZATION=0.75` is a starting
point, not a capacity guarantee. Do not run another inference service on the
same GPU unless its memory allocation is accounted for.

## Independent Cosmos3 NIM

In `turbo-nim`, copy `.env.example` to `.env`. Set the cache directory to an absolute path writable by NIM’s runtime user.
Export `NGC_API_KEY` for model download and authenticate to `nvcr.io` with your
NGC entitlement.

```bash
cd turbo-nim
docker compose -p rtvi-turbo up -d
docker compose -p rtvi-turbo logs -f nim
curl --fail http://localhost:18093/v1/health/ready
curl --fail http://localhost:18093/v1/models
```

The released Cosmos3 container loads the Nano BF16 Reasoner weights.
The default loopback binding permits host-local clients only. For bridged RTVI
or a different host, set `NIM_BIND_ADDRESS` to an appropriate host interface and
restrict access with your firewall; use an authenticated gateway outside trusted
test networks. Do not expose this unauthenticated service publicly.

## RTVI Using NIM

Back in `docker`, copy `streaming.env.example` to `.env`. Set `RTVI_IMAGE` to
an image built from this branch. Set `VIA_VLM_ENDPOINT` to the NIM address
reachable **inside** the RTVI container and set
`VIA_VLM_OPENAI_MODEL_DEPLOYMENT_NAME` to the ID returned by `/v1/models`.
`host.docker.internal` resolves to the Linux host gateway, not its loopback.

```bash
docker compose -p rtvi-remote -f compose.yaml -f compose.nim-streaming.yaml up -d rtvi-server
curl --fail http://localhost:18094/v1/health/ready
```

RTVI decodes the RTSP feed and sends frames to persistent NIM REST sessions.
Do not use `localhost` in the endpoint unless RTVI shares the host network.
The standalone override defaults `OPENAI_MAX_PARALLEL_REQUESTS` to 2. Match
it to the configured NIM session capacity.
The inherited Compose stack includes Kafka and Redis; ensure host ports 9094
and `KAFKA_PORT` are free. Start only one RTVI recipe at a time.

## Optional RTSP Source

Provide an RTSP URL reachable from the RTVI container. You can publish a test
video with MediaMTX, CVLC, or another RTSP-capable tool; none of these tools is
a dependency of RT-VLM. Keep unauthenticated test feeds on a trusted network.
Then run the REST test from the source directory:

```bash
python3 scripts/smoke_rtsp_streaming.py --endpoint http://localhost:18094/v1 \
  --rtsp-url "$RTSP_URL"
```

The test registers a unique camera, requests ordered Streaming VLM captions,
checks nonempty responses, stops inference, and removes the camera even on
failure. It is a functional smoke test, not an accuracy or capacity benchmark.

## Demonstrate the Caption API

These commands use Bash, `curl`, and `jq`. Make the RTSP source available and
wait for both RTVI and NIM readiness first. The NIM path is the live-tested
configuration described below.

In terminal 1, register a unique camera without starting automatic inference:

```bash
export API=http://localhost:18094/v1
export RTSP_URL=rtsp://rtsp-host.example/stream-path
export CAMERA_ID="rtvi-caption-demo-$(date +%s)"
export MODEL=$(curl --fail --silent --show-error "$API/models" | jq -er '.data[0].id')
export ASSET_ID=$(jq -n --arg camera "$CAMERA_ID" --arg url "$RTSP_URL" \
  '{key:"sensor",value:{camera_id:$camera,camera_url:$url,change:"camera_add"}}' | \
  curl --fail --silent --show-error "$API/stream/add" \
    -H 'Content-Type: application/json' --data-binary @- | jq -er '.asset_id')
# Copy this printed export command into terminal 2 for cleanup:
printf 'export API=%q CAMERA_ID=%q ASSET_ID=%q\n' "$API" "$CAMERA_ID" "$ASSET_ID"
```

Then request captions in terminal 1. `curl -N` displays SSE events as they arrive:

```bash
jq -n --arg id "$ASSET_ID" --arg model "$MODEL" '{
  id:$id, model:$model, prompt:"Describe the visible scene briefly.",
  stream:true, inference_mode:"streaming_vlm", streaming_frame_policy:"ordered",
  chunk_duration:1, num_frames_per_second_or_fixed_frames_chunk:4,
  use_fps_for_chunking:true, streaming_window_frames:32,
  vlm_input_width:512, vlm_input_height:288, max_tokens:32, temperature:0
}' | curl --fail --silent --show-error -N "$API/generate_captions" \
  -H 'Content-Type: application/json' --data-binary @-
```

RT-VLM fits each frame inside the requested dimensions, preserves its aspect
ratio, and sends the sampled frames in order. The retention window remains
subject to NIM’s session-token limit. Captions
arrive in `data:` events containing `chunk_responses`; SSE comment/heartbeat
lines are not captions. An abbreviated example of the response shape is:

```text
data: {"chunk_responses":[{"chunk_id":0,"content":"A white bus is parked on the right side of the road...","frame_count":1,"streaming_metrics":{"frame_index":0}}]}
```

After several captions, use terminal 2 with the printed exports to stop inference
**while terminal 1's SSE connection is still open**, then remove the camera:

```bash
curl --fail --silent --show-error -X DELETE "$API/generate_captions/$ASSET_ID"
jq -n --arg camera "$CAMERA_ID" \
  '{key:"sensor",value:{camera_id:$camera,change:"camera_remove"}}' | \
  curl --fail --silent --show-error "$API/stream/remove" \
    -H 'Content-Type: application/json' --data-binary @-
curl --fail --silent --show-error "$API/stream/get-stream-info" | \
  jq --arg camera "$CAMERA_ID" '[.stream_list[] | select(.camera_id == $camera)]'
```

Both cleanup calls should succeed, and the last command should print `[]`.
The SSE request ends with `data: [DONE]`. Avoid Ctrl+C before the explicit stop:
disconnecting also starts automatic teardown, so a simultaneous stop/remove can
receive HTTP 409 while cleanup is in progress. The Python smoke client handles
the demonstrated stop-before-disconnect ordering and retries temporary cleanup
conflicts with a bounded wait.

## Clean up

Stop each deployment with its matching project name and Compose files:

```bash
# Run in turbo-nim:
docker compose -p rtvi-turbo down
# Run in docker, choosing the override you started:
docker compose -p rtvi-remote -f compose.yaml -f compose.nim-streaming.yaml down
```
