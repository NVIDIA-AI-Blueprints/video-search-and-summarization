/*
 * SPDX-FileCopyrightText: Copyright (c) 2024-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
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

#include <iostream>
#include <vector>
#include <array>
#include <memory>
#include <map>
#include <mutex>
#include <utility>
#include <condition_variable>
#include <atomic>
#include <set>
#include <jsoncpp/json/json.h>

#include "error_code.h"
#include "sensor_info.h"
#include "vms_media_interface.h"


inline constexpr auto DEFAULT_RX_SOCKET_BUFFER_SIZE = 1 * 1024 * 1024;
inline constexpr auto DEFAULT_TX_SOCKET_BUFFER_SIZE = 1 * 1024 * 1024;
inline constexpr int DEFAULT_TX_RTP_PACKET_SIZE = 1300;
inline constexpr int DEFAULT_PROXYCLIENT_JITTER_BUFFER_SIZE_MS = 200;
inline constexpr const char* DEFAULT_PROMETHEUS_PORT = "8080";
inline constexpr int DEFAULT_FRAMERATE = 30;
inline constexpr const char* DEFAULT_ENCODING = "H264";
inline constexpr int DEFAULT_BITRATE_KBPS = 8000;
inline constexpr const char* DEFAULT_RESOLUTION = "1920x1080";
inline constexpr int DEFAULT_MAX_GOVLENGTH = 60;
inline constexpr int DEFAULT_QUALITY = 3;
inline constexpr int DEFAULT_ENCODING_INTERVAL = 1;
inline constexpr const char* DEFAULT_PROFILE = "Main";
inline constexpr const char* DEFAULT_WEBRTC_SENDER_QUALITY = "pass_through";
inline constexpr const char* DEFAULT_CUOSD_FONT_TYPE = "DejaVuSansMono.ttf";
inline constexpr const char* WEBRTC_OUT_FALLBACK_SOFTWARE = "software";
inline constexpr const char* WEBRTC_OUT_FALLBACK_PASS_THROUGH = "pass_through";
inline constexpr const char* DEFAULT_IPC_SOCKET_PATH = "/tmp/";

inline constexpr int MAX_TOLERANCE_SECS = 2;
inline constexpr int RETRIES_FOR_DEVICE_ID = 2;
inline constexpr int DEFAULT_FILE_EXPIRY_MINUTES = 60;
inline constexpr const char* DEFAULT_INGRESS_ENDPOINT = "30888/vst";

static const std::string TYPE_VST  = "vst";
static const std::string TYPE_MMS  = "mms";
static const std::string TYPE_EVENT  = "event";
static const std::string TYPE_STREAMER  = "streamer";
static const std::string TYPE_UNKNOWN  = "unknown";

static const std::string VST_REMOTE  = "remote";
static const std::string VST_RTSP  = "vst_rtsp";

namespace nv_vms {

class ISensorControlInterface;
class ISensorDiscoveryInterface;
class SensorControl;

typedef void (*destroyControlObject_t) (ISensorControlInterface*);
typedef void (*destroyDiscoveryObject_t) (ISensorDiscoveryInterface*);

typedef void (*cb_ptr_t)(const std::string, std::shared_ptr<struct SensorInfo>, bool);

enum ModuleId
{
    ModuleInvalid = -1,
    ModuleAll = 0,
    ModuleRtspServer,
    ModuleSensorManagement,
    ModuleStorageManagement,
    ModuleStreamRecorder,
    ModuleLiveStream,
    ModuleReplayStream,
    ModuleStreamBridge,
    ModuleStreamProcessing
};

typedef struct
{
    int64_t frameId = -1;
    int64_t timestamp = 0;
} FrameInfoSeiPayload;

struct DeviceConfig
{
    std::string recorded_video_root;
    std::vector<std::string> stunurl_list;
    std::vector<std::string> static_turnurl_list;
    std::vector<std::string> ntpServers;
    std::string http_port;
    std::vector<std::string> sensor_discovery_interfaces;
    std::string vst_data_path;
    std::string message_broker_topic;
    std::string message_broker_payload_key;
    std::string message_broker_metadata_topic;
    std::string redis_cfg;
    std::string redis_server_env_var;
    std::string kafka_server_address;
    std::string mqtt_broker_address;
    bool enable_notification;
    std::string use_message_broker;
    bool enable_notification_consumer;
    std::string use_message_broker_consumer;
    bool use_sdrc = false;
    std::string message_broker_topic_consumer;
    std::string video_metadata_server;
    bool enable_gem_drawing;
    std::string analytic_server_address;
    std::string calibration_file_path;
    std::string calibration_file_endpoint;
    std::string calibration_mode;
    bool use_camera_groups;
    bool enable_recentering;
    std::string floor_map_file_path;
    std::string floormap_image_endpoint;
    std::string overlay_3d_sensor_name;
    std::string overlay_text_font_type;
    int bbox_debug_font_size;
    int bbox_tolerance_ms;
    bool enable_overlay_skip_frame;
    std::map<std::string, std::vector<int>, std::less<>> color_map;
    Json::Value overlay_class_labels;
    Json::Value overlay_color_code;
    Json::Value overlay_proximity_labels;
    int sensor_discovery_timeout;
    int sensor_discovery_freq_secs;
    int onvif_request_timeout_secs;
    int onvif_sensor_time_sync_interval_secs;
    int onvif_sensor_time_sync_compensation_ms;
    // When true, cache the per-device clock offset (deviceTime - localTime) and
    // reuse it to build the WS-UsernameToken timestamp, instead of doing a
    // GetSystemDateAndTime round-trip before every authenticated ONVIF request.
    // Falls back to a live GetSystemDateAndTime when the offset is stale or unset,
    // and is invalidated on a 401 so a drifted clock self-heals. Set false to
    // restore the legacy per-call behaviour.
    bool onvif_cache_device_time_offset;
    bool enable_perf_logging;
    int max_webrtc_out_connections;
    int max_webrtc_in_connections;
    int max_live_dash_sessions;
    int dash_segment_duration_sec;
    int dash_playlist_length;
    int dash_idle_timeout_sec;
    std::string dash_output_root;
    /* Output bitrate in kbit/s for a DASH session, for both the hardware and
     * the software encoder. Zero means derive it from the picture height. */
    int dash_bitrate_kbps;
    /* Whether every DASH session encodes its own output rather than
     * republishing the source's access units.
     *
     * A segment can only end on a keyframe, so republishing hands the segment
     * grid to whatever the camera happens to do - typically one second, which
     * costs a manifest poll and a fetch every second and, on a link with any
     * latency, takes longer to fetch than the second of media it returns.
     * Encoding costs a decode and an encode per session and a generation of
     * quality, and buys a grid that is ours to choose. */
    bool dash_always_encode;
    std::string storage_config_file;
    size_t total_video_storage_size_MB;
    double storage_threshold_percentage;
    double storage_monitoring_frequency_secs;
    bool enable_aging_policy;
    size_t max_video_download_size_MB;
    bool always_recording;
    bool event_recording;
    int event_record_length_secs;
    int record_buffer_length_secs;
    bool use_software_path;
    bool use_software_encoder;
    std::string use_webrtc_inbuilt_encoder;
    std::string webrtc_in_fixed_resolution;
    int webrtc_in_max_framerate;
    int webrtc_in_video_bitrate_thresold_percentage;
    bool webrtc_in_passthrough;
    std::string webrtc_sender_quality;
    bool enable_rtsp_server_sei_metadata;
    bool enable_proxy_server_sei_metadata;
    bool enable_camera_auto_discovery;
    std::string webservice_access_control_list;
    std::string rtsp_preferred_network_iface;
    int rtsp_server_port;
    int rtsp_server_instances_count;
    bool rtsp_server_use_socket_poll;
    bool rtcp_rtp_port_multiplex;
    int rtsp_in_base_udp_port_num;
    int rtsp_out_base_udp_port_num;
    bool rtsp_streaming_over_tcp;
    int rtsp_server_reclamation_client_timeout_sec;
    std::string server_domain_name;
    bool use_coturn_auth_secret;
    std::vector<std::string> coturn_turnurl_list_with_secret;
    bool use_twilio_stun_turn;
    std::string twilio_account_sid;
    std::string twilio_auth_token;
    bool use_reverse_proxy;
    std::string reverse_proxy_server_address;
    bool use_sensor_ntp_time;
    int max_sensors_supported;
    int stream_monitor_interval_secs;
    int udp_latency_ms;
    bool udp_drop_on_latency;
    uint64_t webrtc_latency_ms;
    bool enable_frame_drop;
    int video_metadata_query_batch_size_num_frames;
    int video_metadata_query_max_threads;
    int video_metadata_wait_timeout_ms;
    bool enable_qos_monitoring;
    std::string qos_logfile_path;
    int qos_data_capture_interval_sec;
    int qos_data_publish_interval_sec;
    bool enable_gst_debug_probes;
    uint32_t rx_socket_buffer_size;
    uint32_t tx_socket_buffer_size;
    uint32_t tx_rtp_packet_size;
    bool enable_packet_pacing;
    uint32_t rtp_packet_pace_time_us;
    uint32_t rtp_packet_batch_size;
    uint32_t proxyclient_jitter_buffer_size_ms;
    bool enable_prometheus;
    std::string prometheus_port;
    bool enable_system_metric;
    int system_metric_interval_sec;
    std::string nv_streamer_directory_path;
    bool nv_streamer_loop_playback;
    bool nv_streamer_seekable;
    bool nv_streamer_sync_playback;
    int nv_streamer_sync_file_count;
    int nv_streamer_sync_data_arrival_timeout_secs;
    size_t nv_streamer_max_upload_file_size_MB;
    std::vector<std::string> media_containers;
    std::vector<std::string> metadata_containers;
    int nv_streamer_rtsp_server_output_buffer_size_kb;
    std::vector<std::string> video_codecs;
    std::vector<std::string> audio_codecs;
    int default_bitrate;
    double default_framerate;
    std::string default_resolution;
    int default_gov_length;
    std::string default_profile;
    double default_quality;
    int default_encoding_interval;
    bool enable_highlighting_logs;
    bool enable_debug_apis;
    bool dump_webrtc_input_stats;
    bool enable_network_bandwidth_notification;
    bool enable_frameid_in_webrtc_stream;
    bool use_http_digest_authentication;
    bool use_multi_user;
    bool enable_user_cleanup;
    int session_max_age_sec;
    std::vector<std::string> multi_user_extra_options;
    std::string nv_org_id;
    std::string nv_ngc_key;
    std::string nv_org_id_key;
    bool use_https;
    bool use_rtsp_authentication;
    std::string password_file_path;
    int webrtc_peer_conn_timeout_sec;
    bool use_video_metadata_protobuf;
    bool enable_grpc;
    std::string grpc_server_port;
    std::string ai_bridge_endpoint;
    int webrtc_in_audio_sender_max_bitrate;
    std::string webrtc_in_video_degradation_preference;
    bool enable_websocket_pingpong;
    int websocket_keep_alive_ms;
    int	webrtc_in_video_sender_max_framerate;
    std::vector<int> gpu_indices;
    std::string rtp_udp_port_range;
    bool webrtc_out_enable_insert_sps_pps;
    int webrtc_out_set_iframe_interval;
    int webrtc_out_set_idr_interval;
    int webrtc_out_min_drc_interval;
    std::string webrtc_out_encode_fallback_option;
    std::string remote_vst_address;
    Json::Value webrtc_port_range;
    Json::Value webrtc_video_quality_tunning;
    std::string device_name;
    std::string device_location;
    bool enable_dec_low_latency_mode;
    bool enable_avsync_udp_input;
    bool use_standalone_udp_input;
    bool enable_silent_audio_in_udp_input;
    bool enable_udp_input_dump;
    bool enable_latency_logging;
    std::string centralize_db_name;
    std::string centralize_db_username;
    std::string centralize_remote_db_password;
    std::string centralize_remote_db_hostaddr;
    std::string centralize_remote_db_port;
    bool use_centralize_local_db;
    bool use_centralize_db;
    int max_centralize_db_conn;
    bool restore_rtsp_streams_on_startup;
    std::string webrtc_out_default_resolution;
    bool enable_ipc_path;
    std::string ipc_socket_path;
    bool ipc_src_buffer_timestamp_copy;
    int  ipc_src_connection_attempts;
    int  ipc_src_connection_interval_us;
    bool ipc_sink_buffer_timestamp_copy;
    bool ipc_sink_buffer_copy;
    bool use_external_peerconnection;
    bool enable_mega_simulation;
    int mega_simulation_delay_min_ms;
    int mega_simulation_delay_max_ms;
    std::string mega_simulation_base_time;
    int default_file_expiry_minutes;
    // When true, the temp-file lookup in tryReuseCachedTempFile (video URL
    // flow) and tryReuseCachedPictureUrl (picture URL flow) is bypassed -
    // every request regenerates a fresh file. Inserts and DB tracking still
    // happen so cleanup/expiry continue to work. Defaults to false so
    // caching remains on; useful in dev/debug deployments where the caller
    // wants to bypass the cache without re-rolling the cache key.
    bool disable_url_caching;
    std::string ingress_endpoint;
    bool use_webrtc_hw_dec;
    bool recorder_enable_frame_drop;
    int recorder_max_frame_queue_size_bytes;
    bool recorder_low_latency;
    std::string webrtc_out_enc_quality_tuning;
    std::string webrtc_out_enc_preset;
    bool enable_drc;
    bool enable_loopback_multicast;
    std::map<ModuleId, std::string> module_endpoints;
    std::string tokkio_plugin_server_url;
    int update_record_details_in_sec; // 5 to 60
    bool enable_cloud_storage;
    std::string cloud_storage_type;
    std::string cloud_storage_endpoint;
    std::string cloud_storage_access_key;
    std::string cloud_storage_secret_key;
    std::string cloud_storage_bucket;
    std::string cloud_storage_region;
    bool cloud_storage_use_ssl;
    bool cloud_storage_object_metadata = false;
    int download_files_timeout_secs;
    int picture_api_timeout_secs;
    int halo_safety_udp_port;
    std::string halo_safety_proximity_class;
    int halo_safety_text_size;
    std::string halo_safety_active_text;
    std::string halo_safety_active_text_color;
    std::string halo_safety_active_text_bg_color;
    std::string halo_safety_inactive_text;
    std::string halo_safety_inactive_text_color;
    std::string halo_safety_inactive_text_bg_color;
    bool enable_telemetry;
    std::string otlp_endpoint;

    DeviceConfig();

    void printInfo();
};

struct DeviceManager
{
    std::string name;
    std::string id;
    std::string location;
    std::string ip;
    std::string user;
    std::string password;
    std::string port;
    std::string url;
    std::string type;
    std::string errorString;
    bool isOnline;
    bool isRemoteDevice;
    bool isRtspAdaptor;
    bool isError;
    std::mutex m_sensorsMutex;
    bool enabled;
    bool needRtspServer;
    std::atomic<bool> m_isRtspServerReady {false};
    bool needStreamMonitoring;
    bool needRecording;
    bool needStorageMngt;
    std::pair<ISensorControlInterface*, destroyControlObject_t> m_sensorControlobjectPair;
    std::vector<std::pair<ISensorDiscoveryInterface*, destroyDiscoveryObject_t>> m_sensorDiscoveryObjectPairList;
    int httpStatusCode;
    cb_ptr_t m_callback;
    private:
        std::map<std::string, std::shared_ptr<SensorInfo>, std::less<>> sensors;
        std::time_t m_lastAccessTime;

private:
    Json::Value getSensorDetails(Json::Value& array, const std::string& in_id);
public:
    DeviceManager();
    ~DeviceManager();
    void registerCallback(cb_ptr_t cb);
    std::map<std::string, std::shared_ptr<SensorInfo>, std::less<>> getSensors();
    std::shared_ptr<SensorInfo> findSensor(const std::string& sensor_id);
    int getSensorsSize();
    bool isSpaceForNewSensor();
    void clearSensorList();
    std::string createUniqueName(std::string name);
    void addSensorList(std::vector<std::shared_ptr<SensorInfo>> list);
    std::string addSensor(std::shared_ptr<SensorInfo>& sensor);
    bool sensorExists(const std::string& id);
    bool isNameExists(const std::string& name);
    int updateSensorInfo(const SensorInfo& sensor);
    void setPTZInfoIntoSensorInfo(std::string id, std::map<PTZAction, ptzRange> ptz);
    std::vector<std::shared_ptr<SensorInfo>> getSensorList(bool fetchFromDB = false);
    std::vector<std::shared_ptr<StreamInfo>> getStreamList(bool fetchFromDB = false);
    std::shared_ptr<SensorInfo> getSensor(const std::string id);
    std::shared_ptr<StreamInfo> getStream(const std::string sensor_id, const std::string stream_id);
    void deleteSensor(const std::string id);
    void removeStream(const std::string& url);
    void removeStream(const std::string& stream_id, const std::string& sensor_id);
    void removeStreamOrSensor(const std::string& stream_id);
    std::map<PTZAction, ptzRange> getSensorPTZInfo(const std::string id);
    void updateSensorListFromDB();
    void replaceSensor(const std::string& old_id, const std::string& new_id);
    void updateDeviceId();
    void updateDeviceName();
    void updateDeviceLocation();
    void updateDeviceDetails();
    void printInfo();
    void deviceManagerInit(ModuleId module_id);
    std::string getDeviceId();
    std::string getDeviceName();
    std::string getDeviceLocation();
    std::string getDeviceType();
    bool isDeviceRemote();
    bool getSensorIdFromStreamId(const std::string& streamId, std::string &sensorId);
    std::string getDeviceURL();
    std::shared_ptr<SensorInfo> getSensorInfo(const std::string& sensor_id, bool fetchFromDB = false);
    // The sensor's name copied under m_sensorsMutex (updateSensorInfo renames it under that lock); empty when the
    // sensor is unknown. Takes no other lock while m_sensorsMutex is held.
    [[nodiscard]] std::string getSensorName(const std::string& sensor_id);
    std::shared_ptr<SensorInfo> searchSensor(const std::string& id);
    void removeStreamsFromSensor(const std::string &sensor_id);
    void updateSensorStatus(const SensorStatus& status);
    std::shared_ptr<SensorInfo> addOrUpdateSensor(const SensorInfo& in_sensor);
    bool requiredRtspServer();
    bool requiredRecording();
    bool requiredStorageMngt();
};
} //nv_vms
