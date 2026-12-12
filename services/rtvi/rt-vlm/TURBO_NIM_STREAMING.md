# Cosmos3 NIM Through RTVI

The [Streaming Compose Deployments](docker/STREAMING_DEPLOYMENT.md) guide connects
standalone RT-VLM to the released Cosmos3 NIM from NVIDIA NGC and includes an RTSP
caption smoke test. Streaming VLM live requests interpret the requested width
and height as upper bounds when using the remote NIM adapter. For example,
`vlm_input_width=512` and `vlm_input_height=288` yield 512×288 frames for a 16:9
source.
