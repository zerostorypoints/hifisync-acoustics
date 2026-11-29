"""acoustics_capture: a measurement node for the hifisync-acoustics engine.

The node long-polls the engine for a record command, records 48 kHz/16-bit PCM (1 channel, or 2
with `channels: [0, 1]` on a stereo microphone) from a passive microphone source into PSRAM,
uploads the WAV and acks. docs/node-firmware.md describes the YAML,
docs/api.md ("Node protocol") the HTTP exchange.
"""

import re

import esphome.codegen as cg
from esphome.components import esp32, microphone, text_sensor
import esphome.config_validation as cv
import esphome.final_validate as fv
from esphome.const import (
    CONF_CHANNELS,
    CONF_ID,
    CONF_MICROPHONE,
    CONF_STATE,
    PLATFORM_ESP32,
)
from esphome.core import CORE

CODEOWNERS = ["@zerostorypoints"]
# Several instances may share one board, each a node of its own with its own microphone (for
# example a PDM and an I2S microphone on the two I2S controllers). _final_validate_instances
# keeps their node ids and tokens distinct and their capture buffers within PSRAM together.
MULTI_CONF = True
# psram: the capture buffer (at most 7.68 MB: 80 s mono or 40 s stereo) only fits in PSRAM.
DEPENDENCIES = ["microphone", "network", "psram"]
AUTO_LOAD = ["json", "text_sensor"]

CONF_ENGINE_URL = "engine_url"
CONF_NODE_ID = "node_id"
CONF_TOKEN = "token"
CONF_MAX_CAPTURE = "max_capture"
CONF_POLL_WAIT = "poll_wait"

# The engine's sweeps are generated at this rate; capture_core.h has the same constant.
SAMPLE_RATE = 48000
# The longest capture the node accepts by default, per channel count.
DEFAULT_MAX_CAPTURE_S = {1: 60, 2: 40}
# The capture buffer is at most this many channel-seconds: 80 s mono or 40 s stereo, 7.68 MB at
# 48 kHz/16 bit. That fits in 8 MB PSRAM with room for the rest of the firmware. Instances on one
# board can record at the same moment, so the limit holds for the sum of their buffers.
MAX_CHANNEL_SECONDS = 80

acoustics_capture_ns = cg.esphome_ns.namespace("acoustics_capture")
AcousticsCaptureComponent = acoustics_capture_ns.class_(
    "AcousticsCaptureComponent", cg.Component
)

_NODE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _engine_url(value):
    value = cv.string_strict(value).strip()
    if not value.startswith("http://"):
        # The worker uses plain esp_http_client without TLS; see docs/node-firmware.md.
        raise cv.Invalid("engine_url must start with http://")
    if "?" in value or "#" in value:
        raise cv.Invalid("engine_url must not carry a query or fragment")
    return value.rstrip("/")


def _node_id(value):
    value = cv.string_strict(value)
    if not _NODE_ID.fullmatch(value):
        raise cv.Invalid(
            "node_id may use only letters, digits, '-' and '_' (1 to 64 characters)"
        )
    return value


def _max_capture(config):
    channels = len(config[CONF_MICROPHONE][CONF_CHANNELS])
    if CONF_MAX_CAPTURE not in config:
        config[CONF_MAX_CAPTURE] = cv.TimePeriod(seconds=DEFAULT_MAX_CAPTURE_S[channels])
    limit_s = MAX_CHANNEL_SECONDS // channels
    if config[CONF_MAX_CAPTURE].total_milliseconds > limit_s * 1000:
        raise cv.Invalid(
            f"max_capture with {channels} channels may be at most {limit_s}s: the PSRAM buffer "
            f"holds at most {MAX_CHANNEL_SECONDS} channel-seconds",
            [CONF_MAX_CAPTURE],
        )
    return config


CONFIG_SCHEMA = cv.All(
    cv.Schema(
        {
            cv.GenerateID(): cv.declare_id(AcousticsCaptureComponent),
            cv.Required(CONF_MICROPHONE): microphone.microphone_source_schema(
                min_bits_per_sample=16,
                max_bits_per_sample=16,
                min_channels=1,
                max_channels=2,
            ),
            cv.Required(CONF_ENGINE_URL): _engine_url,
            cv.Optional(CONF_NODE_ID): _node_id,
            cv.Required(CONF_TOKEN): cv.string_strict,
            # Default 60s with 1 channel, 40s with 2 (_max_capture).
            cv.Optional(CONF_MAX_CAPTURE): cv.All(
                cv.positive_time_period_milliseconds,
                cv.Range(min=cv.TimePeriod(seconds=1), max=cv.TimePeriod(seconds=80)),
            ),
            cv.Optional(CONF_POLL_WAIT, default="25s"): cv.All(
                cv.positive_time_period_seconds,
                cv.Range(min=cv.TimePeriod(seconds=1), max=cv.TimePeriod(seconds=30)),
            ),
            cv.Optional(CONF_STATE): text_sensor.text_sensor_schema(),
        }
    ).extend(cv.COMPONENT_SCHEMA),
    _max_capture,
    cv.only_on([PLATFORM_ESP32]),
)

def _channel_seconds(config):
    return (
        config[CONF_MAX_CAPTURE].total_milliseconds
        / 1000.0
        * len(config[CONF_MICROPHONE][CONF_CHANNELS])
    )


def _final_validate_instances(config):
    """Checks that only matter with two or more instances on one board.

    Runs for each instance; the whole set is checked once, from the first.
    """
    instances = fv.full_config.get().get("acoustics_capture", [])
    if len(instances) < 2 or config[CONF_ID] != instances[0][CONF_ID]:
        return config
    node_ids = []
    for index, instance in enumerate(instances):
        if CONF_NODE_ID not in instance:
            # The default, the device name, would be the same for every instance.
            raise cv.Invalid(
                "with more than one acoustics_capture, each needs its own node_id",
                ["acoustics_capture", index, CONF_NODE_ID],
            )
        node_ids.append(instance[CONF_NODE_ID])
    if len(set(node_ids)) != len(node_ids):
        raise cv.Invalid(
            f"acoustics_capture node_ids must differ: {', '.join(node_ids)}"
        )
    tokens = [instance[CONF_TOKEN] for instance in instances]
    if len(set(tokens)) != len(tokens):
        # The engine binds a node token to one node id; a shared token fails to register.
        raise cv.Invalid(
            "each acoustics_capture needs its own node token (a token belongs to one node)"
        )
    total = sum(_channel_seconds(instance) for instance in instances)
    if total > MAX_CHANNEL_SECONDS:
        parts = ", ".join(
            f"{instance[CONF_NODE_ID]} {_channel_seconds(instance):g}" for instance in instances
        )
        raise cv.Invalid(
            f"acoustics_capture instances together need {total:g} channel-seconds of PSRAM "
            f"({parts}); at most {MAX_CHANNEL_SECONDS} fit, because they can record at the same "
            f"time. Lower max_capture, for example to {MAX_CHANNEL_SECONDS // len(instances)}s "
            f"each for mono instances"
        )
    return config


FINAL_VALIDATE_SCHEMA = cv.All(
    cv.Schema(
        {
            cv.Required(
                CONF_MICROPHONE
            ): microphone.final_validate_microphone_source_schema(
                "acoustics_capture", sample_rate=SAMPLE_RATE
            ),
        },
        extra=cv.ALLOW_EXTRA,
    ),
    _final_validate_instances,
)


async def to_code(config):
    var = cg.new_Pvariable(config[CONF_ID])
    await cg.register_component(var, config)

    # Passive: another component (sound_level with passive: false) keeps the microphone running;
    # this source never starts or stops it.
    mic_source = await microphone.microphone_source_to_code(
        config[CONF_MICROPHONE], passive=True
    )
    cg.add(var.set_microphone_source(mic_source))
    cg.add(var.set_channels(len(config[CONF_MICROPHONE][CONF_CHANNELS])))

    cg.add(var.set_engine_url(config[CONF_ENGINE_URL]))
    cg.add(var.set_node_id(config.get(CONF_NODE_ID, CORE.name)))
    cg.add(var.set_token(config[CONF_TOKEN]))
    cg.add(var.set_max_capture_s(config[CONF_MAX_CAPTURE].total_milliseconds / 1000.0))
    cg.add(var.set_poll_wait_s(config[CONF_POLL_WAIT].total_seconds))

    if state_config := config.get(CONF_STATE):
        sens = await text_sensor.new_text_sensor(state_config)
        cg.add(var.set_state_sensor(sens))

    # ESPHome leaves ESP-IDF's HTTP client out of the build unless a component asks for it.
    esp32.include_builtin_idf_component("esp_http_client")
