# OnStar for Home Assistant (unofficial)

A native Home Assistant custom integration for GM vehicles with OnStar (Chevrolet, GMC, Buick, Cadillac): diagnostics sensors, location, door lock, horn and lights, and **remote start with an adjustable run time**. It needs no MQTT and no add-on.

It uses GM's private mobile API, ported to Python from [BigThunderSR/OnStarJS](https://github.com/BigThunderSR/OnStarJS). GM can change or block that API at any time. This integration is not affiliated with GM or OnStar. Only US and Canadian accounts are known to work.

## Install

**HACS:** HACS → ⋮ → Custom repositories → add this repo as type *Integration* → install **OnStar (unofficial)** → restart Home Assistant.

**Manual:** copy `custom_components/onstar` into your HA `config/custom_components/` folder → restart.

Then go to **Settings → Devices & services → Add integration → OnStar (unofficial)**.

## Signing in

GM blocks scripted logins, so you sign in once yourself in a desktop browser:

1. Choose **Sign in with my browser**.
2. Open your browser's developer tools (F12). In Chrome or Edge, have the **Console** visible. In Firefox, use the **Network** tab.
3. Click the GM link shown in Home Assistant and sign in normally, including GM's verification code.
4. The last page tries to open `msauth.com.gm.myCadillac://auth/?code=…` and seems to do nothing. Copy that full address:
   - **Chrome or Edge:** from the Console line *"Failed to launch 'msauth.com.gm.myCadillac://auth/?code=…'"*
   - **Firefox:** from the last request in the Network tab (the **Location** response header)
5. Paste it into Home Assistant within a couple of minutes, since codes expire quickly and work only once.

From then on the integration renews its tokens itself. If GM ever ends the session (often after about 60–90 days), Home Assistant shows a **Reconfigure** prompt, and you repeat the sign-in.

**Already use the OnStar2MQTT add-on or the OnStar Auth Token Saver extension?** Choose **Paste a microsoft_tokens.json** and paste the contents of that file.

## What you get

| Entity | Notes |
|---|---|
| Sensors for every diagnostic element GM reports | Odometer, tire pressures, oil life, fuel/battery, and so on. Which ones appear depends on the vehicle, and new ones are added automatically. |
| Vehicle health | Overall status, with recommended action as an attribute. |
| Device tracker | Last known position from OnStar. Use the **Refresh location** button to ask the car for a fresh fix. |
| Doors lock | Lock and unlock. *Assumed state:* GM doesn't report the actual lock status, so this shows the last command sent. |
| Remote start / Stop remote start | Runs for the vehicle's own time; the `onstar.remote_start` action takes `minutes` for a shorter or extended run. |
| Remote start temperature | Cabin temperature sent with a start, 60 to 90 °F, like "Set to" in GM's app. Only for vehicles with cabin preconditioning (most EVs). Changing it during a run sends the new temperature to the car. |
| Remote start ends | Timestamp of the current run (`running`, `extended`, `max_minutes`, `minutes_per_start`, `extension_type`, `ignition` and `last_error` attributes). |
| Honk and flash / Flash lights / Stop horn and lights | |
| Lock trunk / Unlock trunk | Disabled by default. Enable them if your vehicle supports it. |
| Refresh data / Refresh location | Diagnostic buttons. |

Buttons only appear for commands your vehicle lists as supported. If GM doesn't return a command list, all of them appear.

## Remote start status comes from the car

Every 15 minutes (an option; 0 turns it off), and every 2 minutes during a run, the integration asks the car to report in and reads its remote start and cabin preconditioning state. A start made from GM's app, the key fob or the car's own schedule therefore shows on the **Remote start ends** sensor (`started_elsewhere`), and a run that ends early clears. Each check contacts the car.

## Adjustable remote start run time

GM's remote start command has no duration setting. The vehicle runs for a fixed cycle and allows one extension before the key has to be used. The cycle length is read from GM's vehicle details, the same figure GM's app shows (`minutes_per_start` on the **Remote start ends** sensor). This integration works around the missing setting:

- **Shorter than one cycle:** it starts the car, then sends *cancel start* at the time you chose.
- **Longer than one cycle:** it sends a second start 90 seconds before the first cycle ends. It then cancels at your time, or lets the car shut itself off at the limit.
- **Maximum** ≈ 2 × cycle − 1.5 minutes (18.5 minutes for a 10-minute vehicle). Longer requests are capped.

If GM reports no cycle length for your vehicle, set it under **Configure** (most cars are 10 minutes, some newer ones are 15 or 20). You can also turn off the extension there.

While a run is on, the integration reads the car's ignition state every 10 seconds, as GM's app does, and ends the run in Home Assistant when the car reports it has stopped. The `ignition` attribute shows the last reading.

Commands go through GM's cloud, so the stop can land 10–60 seconds off from your chosen time. If Home Assistant restarts mid-run, the pending stop is lost, and the car shuts off at the end of its normal cycle.

### In automations

```yaml
action: onstar.remote_start
data:
  minutes: 15          # optional, defaults to the run-time slider
```

```yaml
action: onstar.cancel_remote_start
```

If you have more than one OnStar vehicle, add `config_entry_id`.

## Options

- **Update interval** (default 30 min, minimum 10) for diagnostics. GM rate-limits, and polling too often can get commands throttled.
- **Location interval while driving** (default 15 s) and **while parked** (default 60 s). The car streams its position to GM while it is driving; these read GM's copy and don't contact the car. After errors or a 429 the integration waits longer by itself.
- **Run time per remote start**: your vehicle's cycle length, used only if GM does not report it.
- **Allow a second start to extend the run time**

## Troubleshooting

- Add this to `configuration.yaml` to get debug logs:
  ```yaml
  logger:
    logs:
      custom_components.onstar: debug
  ```
- *Rate limit hit (429):* wait several minutes, and raise the update interval.
- *Sign-in code rejected:* the code was used already or took too long. The form gives you a new link, so sign in again and paste right away.
- Lock or start fails with HTTP 400 on every attempt: your vehicle may only support the legacy API. The integration falls back to it automatically. If it still fails, open an issue with debug logs (remove your VIN and tokens first).

## License

MIT. Portions are ported from OnStarJS (BigThunderSR, samrum, metheos).
