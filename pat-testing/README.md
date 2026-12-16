# PAT + Mobilinkd RF Debug Harness (`pat-testing/`)

This folder provides a self-contained, git-safe **Pat Winlink client** test harness for debugging **AX.25 v2.2** and **Winlink B2F** sessions over RF against **`rmsgateway-next` (`K7NGS-5` on `144.930 MHz`)** using a **Mobilinkd Bluetooth KISS TNC** attached to this Linux workstation.

## Why `tncd` + `ax25+agwpe`?

- Modern Linux kernels such as `7.3.5-1-t2-noble` omit the in-tree `ax25` and `mkiss` kernel modules (`AF_AX25` returns `EAFNOSUPPORT`), so `kissattach` + Pat's `ax25+linux` engine cannot be used.
- Mobilinkd TNCs are **pure KISS** modems, whereas Pat's `serial-tnc` engine is for Kenwood/TNC2 command-mode TNCs.
- Pairing Pat's **`ax25+agwpe`** engine (`127.0.0.1:8000`) with **`tncd`** (`ben-kuhn/tncd`, a Go userspace AGWPE-to-KISS daemon) gives us:
  1. An **independent, standards-compliant AX.25 v2.2 Layer-2 stack** to validate `src/rmsgateway/ax25/session.py`.
  2. Full client-side AX.25/KISS hex + frame logging (`tncd -vvv -tt`) alongside Pat's `AGWPE_DEBUG=1` and B2F logs.
  3. Full access to the official upstream Go source trees (`la5nta/pat`, `la5nta/wl2k-go`, and `ben-kuhn/tncd`) under git-ignored `pat-testing/src/`.

```text
Pat (K7NGS-10, AGWPE_DEBUG=1)
  ──TCP 127.0.0.1:8000 (AGWPE)──► tncd (-vvv -tt)
  ──KISS serial (/dev/rfcomm0)──► Mobilinkd BT TNC ──► Test Radio (144.930 MHz)
  ══RF 1200-baud AFSK AX.25══► Gateway Radio ──► Direwolf (:8011) ──► rmsgateway-next (K7NGS-5)
```

---

## 1. Prerequisites

- **Go toolchain** (`go` 1.24+) and `git`
- **Mobilinkd TNC** paired via Bluetooth and bound to `/dev/rfcomm0` (with your user in the `dialout` group), attached to a test radio tuned to **`144.930 MHz`** (simplex, low power / dummy load or local proximity)
- Optional for synchronized gateway capture: `kubectl` access to the `hamradio` namespace and `curl` reachability to `https://rms.microk8s.internal`

---

## 2. Bootstrap (`setup.sh`)

Run the idempotent bootstrap script from the repository root:

```bash
./pat-testing/setup.sh
```

This will:
1. Clone official upstream sources into git-ignored `pat-testing/src/`:
   - `pat-testing/src/pat` (`https://github.com/la5nta/pat.git`)
   - `pat-testing/src/wl2k-go` (`https://github.com/la5nta/wl2k-go.git`, checked out to the exact version pinned in `pat/go.mod`)
   - `pat-testing/src/tncd` (`https://github.com/ben-kuhn/tncd.git`)
2. Compile `pat-testing/bin/pat` and `pat-testing/bin/tncd` locally.
3. Scaffold git-ignored `pat-testing/config.json` (`chmod 600`) and `pat-testing/tncd.ini` from the `.example` templates.
4. Verify `/dev/rfcomm0` read/write permissions.

To pull upstream updates and rebuild later:

```bash
./pat-testing/setup.sh --update
```

---

## 3. Configure Local Credentials

Edit the git-ignored `pat-testing/config.json` and fill in your Winlink password:

```json
{
  "mycall": "K7NGS-10",
  "secure_login_password": "<your-winlink-password>"
}
```

> **Important:** Keep `mycall` (and `[server] callsign` in `pat-testing/tncd.ini`) distinct from the gateway callsign `K7NGS-5` (for example, use `K7NGS` with SSID `0`, which matches your primary Winlink account cleanly without triggering unconfirmed-SSID warnings). Never commit `pat-testing/config.json` or `pat-testing/tncd.ini` (both are git-ignored).

If `/dev/rfcomm0` is not bound after a reboot, re-bind the Mobilinkd TNC3 RFCOMM channel (`sudo rfcomm bind 0 <BT_MAC> 6`) and keep `type = serial` in `pat-testing/tncd.ini` (on dual-mode Bluetooth adapters such as T2 MacBooks, direct BlueZ sockets can fail with `le-connection-abort-by-local`).

---

## 4. Run Dual-Sided RF Tests

### Terminal 1 — Start `tncd` (AGWPE ↔ Mobilinkd KISS bridge)

> **Note:** `./pat-testing/setup.sh` compiles both `pat` and `tncd` from upstream Go source into `pat-testing/bin/` (requires `go` 1.24+). Run `./pat-testing/setup.sh` first if `pat-testing/bin/tncd` is not present.

```bash
./pat-testing/run-tncd.sh
```

Confirm `tncd` opens `/dev/rfcomm0` and listens on `127.0.0.1:8000`. All AX.25 frames and raw KISS hex dumps are streamed to stdout and `pat-testing/captures/tncd-latest.log`.

### Terminal 2 — Run a Synchronized Pat RF Session

- **Empty B2F handshake / mail check against `K7NGS-5`:**

  ```bash
  ./pat-testing/run-pat-session.sh connect
  ```

- **Send a small test Winlink message over RF:**

  ```bash
  ./pat-testing/run-pat-session.sh send K7NGS "RF Harness Test" "Testing Pat -> K7NGS-5 over Mobilinkd"
  ```

- **Telnet control baseline (compare against real Winlink CMS B2F behavior):**

  ```bash
  ./pat-testing/run-pat-session.sh telnet
  ```

- **Launch Pat Web UI (isolated on `http://127.0.0.1:8085`):**

  ```bash
  ./pat-testing/run-pat-session.sh http
  ```

---

## 5. Inspecting Dual-Sided Captures & Reference Source

Each `connect` or `send` run creates a timestamped bundle under `pat-testing/captures/<YYYYMMDD-HHMMSS>/`:

| File | Side | Contents |
| :--- | :--- | :--- |
| `pat-stdout.log` | Client (Pat) | Live `AGWPE_DEBUG=1` AGWPE frames + B2F session transcript |
| `pat-internal.log` | Client (Pat) | Pat internal application log |
| `pat-events.json` | Client (Pat) | Structured Pat connect/exchange event log |
| `tncd-session.log` | Client (`tncd`) | Decoded AX.25 v2.2 frames (`SABM`/`UA`/`I`/`RR`/`REJ`/`DISC`) + raw KISS hex |
| `gateway.log` | Server (`rmsgateway-next`) | `kubectl -n hamradio logs -f deployment/rmsgateway-next` from the same window |
| `gateway-frames.json` | Server (`rmsgateway-next`) | Snapshot of `https://rms.microk8s.internal/frames?limit=200` |
| `gateway-sessions.json` | Server (`rmsgateway-next`) | Snapshot of `https://rms.microk8s.internal/sessions` |

### Key Upstream Source Files for Protocol Comparison

- **Winlink B2F / FBB handshake & proposals:** `pat-testing/src/wl2k-go/fbb/` (`wl2k.go`, `handshake.go`, `proposal.go`, `b2f.go`, `secure.go`)
- **LZHUF message compression:** `pat-testing/src/wl2k-go/lzhuf/`
- **Pat AGWPE client driver:** `pat-testing/src/wl2k-go/transport/ax25/agwpe/`
- **Userspace AX.25 v2.2 state machine:** `pat-testing/src/tncd/ax25/` and `pat-testing/src/tncd/kiss/`
- **Gateway implementation under test:** `src/rmsgateway/ax25/session.py` and `src/rmsgateway/proxy/session.py`

---

## 6. Mobilinkd TNC3 RX Audio Calibration (`monitor-tnc3.py`)

You can inspect and calibrate the Mobilinkd TNC3's RX audio input level and internal `input_gain` directly from this Linux workstation over `/dev/rfcomm0` without pairing a phone app:

```bash
# Pause tncd first (Ctrl-C in Terminal 1) so /dev/rfcomm0 is free, then stream live RX levels:
python3 ./pat-testing/monitor-tnc3.py

# Drop TNC3 internal input_gain (0..4 on TNC3 2.1.1) and persist to EEPROM:
python3 ./pat-testing/monitor-tnc3.py --set-input-gain 0 --save

# Or run TNC3's built-in automatic gain/twist calibrator (with HT SQL=0 open squelch):
python3 ./pat-testing/monitor-tnc3.py --auto-adjust --save
```

While streaming, trigger a live gateway beacon from another terminal (`curl -sS -X POST --cacert certs/root_ca.crt https://rms.microk8s.internal/api/beacon/send`) and verify:

- **HT settings:** Disable **Battery Save / Power Save** (battery save sleeps the HT receiver every ~500 ms and chops off Frame 1 of every downlink burst), set **SQL = 0** (open squelch) for calibration, and keep HT volume moderate (~25–35%).
- **TNC3 RX target:** Open-squelch white noise around **80–86%** (`raw ~ 80–130`) and live `K7NGS-5` packets around **60–75%** (`raw ~ 35–80`) with zero `CLIP!` (`raw < 245`). With `input_gain = 0` saved to EEPROM, live RF Winlink sessions achieved **0 retries in 12.2 s** and clean 18 KB multi-frame email delivery.

---

## 7. Troubleshooting

- **`/dev/rfcomm0: permission denied`:** Add your user to `dialout` (`sudo usermod -aG dialout "$USER"`) and start a new login shell.
- **`AGWPE TNC initialization failed: connection refused`:** Ensure `./pat-testing/run-tncd.sh` is running and bound to `127.0.0.1:8000`.
- **No UA reply to SABM over RF:** Verify the test radio is tuned to `144.930 MHz` simplex with CTCSS/DCS tones disabled, HT Power Save is OFF, Mobilinkd RX level is calibrated via `monitor-tnc3.py`, and `https://rms.microk8s.internal/frames` shows incoming frames from your callsign.
- **High downlink retry rate / Frame 1 drops:** Check for HT Battery Save ON or TNC3 ADC clipping (`raw=254/255`) using `pat-testing/monitor-tnc3.py`.
- **Skip cluster capture during offline tests:** Run with `CAPTURE_GATEWAY=false ./pat-testing/run-pat-session.sh connect`.
