"""Constants for the OnStar integration."""

DOMAIN = "onstar"

CONF_DEVICE_ID = "device_id"
CONF_MS_TOKENS = "ms_tokens"
CONF_GM_TOKEN = "gm_token"
CONF_VIN = "vin"
CONF_BRAND = "brand"

CONF_SCAN_INTERVAL = "scan_interval"
CONF_RUN_MINUTES_PER_START = "run_minutes_per_start"
CONF_ALLOW_EXTENSION = "allow_extension"
CONF_SEND_TEMPERATURE = "send_cabin_temperature"

CONF_LIVE_INTERVAL = "live_interval"
CONF_PARKED_INTERVAL = "parked_interval"

DEFAULT_SCAN_INTERVAL = 30  # minutes; GM rate-limits aggressively
MIN_SCAN_INTERVAL = 10
# Seconds between reads of GM's cached location. These don't contact the car.
DEFAULT_LIVE_INTERVAL = 15  # while it is driving; the app itself uses 3-5
DEFAULT_PARKED_INTERVAL = 60
MIN_LOCATION_INTERVAL = 5
MAX_LOCATION_BACKOFF = 30 * 60
MAX_LOCATION_FAILURES = 5
# Used only when GM's vehicle details give no remote start timer.
DEFAULT_RUN_MINUTES_PER_START = 10  # most GM vehicles; some newer ones are 15 or 20
DEFAULT_ALLOW_EXTENSION = True

# Send the second ("extend") start this many seconds before the first one ends.
EXTEND_LEAD_SECONDS = 90

# After a start the app reads the car's ignition state every 10 seconds.
IGNITION_POLL_SECONDS = 10
# The app refuses to extend or reset the timer in the first 30 seconds of a run.
EXTEND_LOCKOUT_SECONDS = 30
EXTENSION_NOT_SUPPORTED = "NOT_SUPPORTED"
MAX_RUN_MINUTES = 180

# Whether a start carries a cabin temperature: the app sends one to vehicles
# entitled to cabin preconditioning. "auto" follows the vehicle details.
SEND_TEMPERATURE_AUTO = "auto"
SEND_TEMPERATURE_ALWAYS = "always"
SEND_TEMPERATURE_NEVER = "never"
SEND_TEMPERATURE_CHOICES = [SEND_TEMPERATURE_AUTO, SEND_TEMPERATURE_ALWAYS, SEND_TEMPERATURE_NEVER]
# The app's own limits and default for the cabin temperature, in Fahrenheit.
MIN_CABIN_F = 60
MAX_CABIN_F = 90
DEFAULT_CABIN_F = 72

SERVICE_REMOTE_START = "remote_start"
SERVICE_CANCEL_REMOTE_START = "cancel_remote_start"
ATTR_MINUTES = "minutes"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"

# Asking the car to report whether a remote start is on, so one started from
# GM's app or the key fob shows up too. 0 turns the idle checks off.
CONF_CAR_CHECK_MINUTES = "car_check_minutes"
DEFAULT_CAR_CHECK_MINUTES = 15
RUN_CHECK_SECONDS = 120
PROBE_WAIT_SECONDS = 30
