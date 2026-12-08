# Putting val:grind on an Oracle Always Free machine

> **This is the fallback, not the target.** `fly.toml` in the repository root is
> the target: a Fly Machine reads a frame in 1.82s against this box's 13.2s. What
> Oracle buys is a process nothing stops, because Fly stops a Machine 300 seconds
> after it starts — so this is the host for a scan that may finish slowly, and Fly
> is the host for one that has to finish fast.
>
> It is also what is serving today: the Fly trial ended on 2026-11-28 and this
> account cannot deploy there without a card, so the target is an intent rather
> than a current address. OPEN.md section 10 has that.
>
> The five-minute kill that drove the move here was the free trial's, and a card
> lifted it. Fly has since replaced that trial with a Free Plan whose docs describe
> no such stop; nobody has re-measured, because this account cannot deploy. OPEN.md
> section 8 has the measurement and section 10 the resume path that makes a stop
> survivable whatever causes it. The rest of this runbook is accurate and maintained.

Why here: it is the only host that is genuinely free forever *and* changes
nothing about how the app works. The public IPv4 is included, the disk is a
real disk so SQLite stays exactly as it is, outbound transfer is 10 TB a
month, and the architecture is supported — so not one line of code differs
from what runs on your laptop.

What it was written to replace: a Fly Machine stopped every five minutes, which
at the time meant no scan ever finished. That stop was the trial's; what has changed
since is that a scan now resumes across windows, and that the trial itself is gone. A full 100-match
scan needed **about 13.5 minutes** uninterrupted (measured: 341s of ingest, 461s
of resolve) — a figure that predates the ingest and resolve work in OPEN.md
sections 12 and 13 and should not be quoted as current.

---

## Current status — steps 1 and 2 are DONE

The account exists and the machine is built and running. Confirmed over SSH
on 19 November 2026:

| | |
|---|---|
| Instance | `valgrind` — **Running** |
| Public IP | **129.159.174.254** |
| SSH user | `ubuntu` |
| Shape | VM.Standard.E2.1.Micro — Always Free-eligible |
| CPU / RAM | 1 OCPU (2 threads), 952 MB usable |
| OS | Ubuntu 24.04.5 LTS, x86_64 |
| Region / AD | us-ashburn-1, AD-2 |
| Network | 0.48 Gbps, public IPv4 included free |

```bash
ssh ubuntu@129.159.174.254
```

**Why the micro and not the 12 GB Arm machine.** Ampere A1 was out of host
capacity in *all three* Ashburn availability domains — AD-2, AD-1 and AD-3
were each refused by the API, despite the console claiming A1 was available
in any of them. This is the well-known Arm shortage. The micro is the
documented fallback, and A1 can be retried another day and the instance
replaced. It is worth retrying: see what the shape actually costs you, two
sections down.

**Retry log.** Keep this, so the next attempt knows whether anything has
changed rather than guessing:

| Date | Result |
|---|---|
| 2026-11-19 | AD-1, AD-2, AD-3 all refused |
| 2026-11-20 | AD-1, AD-2, AD-3 all refused, same error |

The error is `Out of capacity for shape VM.Standard.A1.Flex in availability
domain AD-n. Create the instance in a different availability domain or try
again later.` Nothing about the form causes it — the same form with
`VM.Standard.E2.1.Micro` builds immediately. Switching availability domain
in the wizard re-checks capacity on the spot and shows the refusal without
your having to press **Create** again, so three domains cost one pass.

Do not try another region to get around it. Always Free resources exist only
in the tenancy's home region, which here is `us-ashburn-1`; an instance
anywhere else is billable.

One trap worth recording: the console filters the image list by the selected
shape, so once an Arm image is chosen the micro shape greys out as "not
compatible", and the Arm-only image list gives no way back. The fix is to
pick the **shape first**, while the image is still the x86 default, then
change the image.

**Do not click "Upgrade to Pay As You Go".** The account is currently limited
to Always Free resources, which is what makes accidental charges impossible.

### It is deployed and live

**<https://129-159-174-254.sslip.io>** — val:grind, behind the shared
password, on a real Let's Encrypt certificate.

Steps 3 to 8 below are done. What was actually built:

| | |
|---|---|
| Firewall | iptables 80/443 open and persisted, **and** VCN ingress rules added to the public subnet's security list |
| Docker | 29.1.3 with Compose 2.40.3, from Ubuntu's own packages |
| Stack | `app` + `caddy`, both running, app reachable only through Caddy |
| HTTPS | Let's Encrypt, verified from outside (`ssl_verify_result=0`) |
| Gate | 401 without the password, 200 with it |
| Survives reboot | **tested** — rebooted and back up unattended in 60s |
| Reclamation guard | systemd timer hourly, logging to `/var/log/clipsvalorant-keepalive.log` |

**No DuckDNS needed after all.** `129-159-174-254.sslip.io` is a free
wildcard-DNS hostname that resolves to this machine's IP, which is enough for
Let's Encrypt to issue a certificate. No signup, no token, no domain. If the
IP ever changes, the hostname changes with it — that is the one trade against
DuckDNS, and `.env` still has the DuckDNS fields ready if you'd rather switch.

**The keepalive is a systemd timer, not cron.** This image ships without the
`cron` package, and `crontab -` fails *silently* there — the worst possible
failure mode for the thing standing between you and reclamation. The timer
units are `clipsvalorant-keepalive.{service,timer}` in this directory.

---

## 1. Create the account

Go to <https://www.oracle.com/cloud/free/> and sign up.

**The one irreversible choice is your home region.** Your free resources only
exist there and it cannot be changed later. It matters more than it looks: a
scan makes about **9,000 outbound API calls**, so every extra 10ms of round
trip is potentially minutes of scan time. Pick the region closest to you and
your friends — `eu-frankfurt-1`, `ap-mumbai-1`, `ap-singapore-1`,
`us-ashburn-1` and so on.

Then generate an SSH key if you do not have one. On Windows:

```bash
ssh-keygen -t ed25519 -C "oracle-valgrind"
```

The public key you will paste is in `C:\Users\Omer\.ssh\id_ed25519.pub`.

---

## 2. Create the instance

Console → **Compute** → **Instances** → **Create instance**.

**Shape — try these in order.** Click *Change shape* → *Ampere* and ask for:

| Preference | Shape | OCPU / RAM | Notes |
|---|---|---|---|
| **First choice** | `VM.Standard.A1.Flex` | **2 OCPU / 12 GB** | Arm. 16× the CPU and 12× the RAM of the fallback, same $0. |
| Fallback | `VM.Standard.E2.1.Micro` | 1/8 OCPU / 1 GB | x86. Always available when Arm is not. |

Set the Arm shape to **exactly 2 OCPU and 12 GB** — that is what the Always
Free monthly allowance covers running 24/7 (1,500 OCPU-hours ÷ 730 ≈ 2.05,
and 9,000 GB-hours ÷ 730 ≈ 12.3). Asking for more silently makes it billable.

If you get **"Out of host capacity"**, that is normal for Arm and not
something you did wrong. Either retry over a few hours or take the
E2.1.Micro. *Everything below is identical for either shape*, because the
image is built on the machine and picks up its own architecture.

**The micro is a fallback, not an equal.** This runbook used to say the app
was network-bound and barely touched the CPU, so 1/8 OCPU was "genuinely
workable". That was written before anything was measured and it is wrong.
Layer 5 reads VOD frames with OCR, which is pure CPU, and the difference is
not subtle:

| | 12-core laptop | this 1/8 OCPU micro |
|---|---|---|
| One VOD frame, decode + OCR | ~1.6s | ~13.2s |
| One match, end to end | ~4.7s | ~34s |
| 100 matches | 461s | over 50 minutes |

Both numbers are measured, the laptop's from `ingested_at` and
`last_resolved_at` across a full 100-match scan. Same code, same API keys:
the whole of the difference is the hardware. A scan on the micro is not
slightly slower, it is seven times slower, and it is why a wide window feels
broken rather than merely patient. If A1 has capacity, take it.

I verified the Arm question directly rather than guessing: every dependency
has an `aarch64` wheel on PyPI — `onnxruntime` 1.32.0, `numpy`, `pillow`,
`opencv-python`, `pydantic-core`, `shapely`, `pyclipper` — and
`rapidocr-onnxruntime` is pure Python. Nothing needs compiling from source.

**The rest of the form:**
- **Image:** Canonical Ubuntu 24.04 (the commands below assume it)
- **Boot volume:** 50 GB is fine. Always Free gives 200 GB total across all
  volumes, so don't take more than you need if you want a second instance.
- **Networking:** keep *Assign a public IPv4 address* — **yes**. This is the
  thing Google charges for and Oracle does not.
- **SSH keys:** *Paste public key*, and paste yours. The field is at the
  bottom of the **Networking** step, not under Basic information where you
  would look for it, and it is not on the review page at all — so a form
  that looks complete can still be one you cannot log into. The default is
  *Generate a key pair for me*, which hands you a new private key to
  download and keep; pasting the key you already have is one less secret to
  look after.

Create it, then note the **public IP address** from the instance page.

```bash
ssh ubuntu@YOUR_PUBLIC_IP
```

---

## 3. Open the firewall — in both places

This is the step that wastes everyone's afternoon. Oracle filters traffic in
two independent layers and opening one does nothing on its own.

**Layer 1 — the virtual network.** Instance page → *Virtual cloud network* →
*Security Lists* → the default list → **Add Ingress Rules**, twice:

| Source CIDR | Protocol | Destination port |
|---|---|---|
| `0.0.0.0/0` | TCP | `80` |
| `0.0.0.0/0` | TCP | `443` |

**Layer 2 — the machine itself.** Oracle's Ubuntu images ship with iptables
rules that permit almost nothing but SSH:

```bash
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT
```

```bash
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT
```

```bash
sudo netfilter-persistent save
```

(On an Oracle Linux image it is firewalld instead:
`sudo firewall-cmd --permanent --add-service=http --add-service=https && sudo firewall-cmd --reload`.)

Docker publishes ports through its own chains and can sometimes reach a
container despite those INPUT rules, so this may appear unnecessary — do it
anyway rather than depend on that. You can confirm the whole path later with
the health check in step 8.

---

## 4. Get a hostname — you already have one

Caddy needs a real hostname to get a certificate; Let's Encrypt will not
issue one for a bare IP. **There is nothing to sign up for.** sslip.io is
free wildcard DNS that resolves any hostname containing an IP address to that
address, so your machine already has a name:

```
129.159.174.254  ->  129-159-174-254.sslip.io
```

Take your public IP, swap the dots for hyphens, append `.sslip.io`. That is
`SITE_HOST`. No account, no token, no domain, and Let's Encrypt issues
against it happily — that is what is serving this machine today.

The one trade is that the name follows the IP, so recreating the instance
changes the URL. If you would rather have a name that survives that, DuckDNS
is free and permanent: sign in at <https://www.duckdns.org/>, create a
subdomain, point it at the IP, and copy your **token** from the top of the
page. `.env.example` keeps `DUCKDNS_DOMAIN` and `DUCKDNS_TOKEN` for exactly
that case, and `keepalive.sh` refreshes the record when they are filled in
and silently skips it when they are not.

---

## 5. Install Docker

```bash
sudo apt-get update && sudo apt-get install -y ca-certificates curl git
```

```bash
curl -fsSL https://get.docker.com | sudo sh
```

```bash
sudo usermod -aG docker ubuntu && newgrp docker
```

---

## 6. Get the code and write the secrets

```bash
sudo git clone https://github.com/omer-khawar/clipsvalorant.git /opt/clipsvalorant && sudo chown -R ubuntu:ubuntu /opt/clipsvalorant
```

```bash
cd /opt/clipsvalorant/deploy && cp .env.example .env && nano .env
```

Fill in `SITE_HOST` — the sslip.io name from step 4, or your DuckDNS one —
your `HENRIK_API_KEY`, the two Twitch values, and **set `CLIPS_PASSWORD`**.
The machine is on a public hostname; without a password anyone who finds it
spends your API quota and can see whose matches have been scanned.

Leave `DUCKDNS_DOMAIN` and `DUCKDNS_TOKEN` empty unless you chose DuckDNS.
The keepalive checks whether they are set before using them.

---

## 7. Start it, and keep it started

```bash
sudo cp /opt/clipsvalorant/deploy/clipsvalorant.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now clipsvalorant
```

The first run builds the image, which pulls ffmpeg and a few hundred MB of
wheels. Expect several minutes, and longer on the 1/8-OCPU shape.

```bash
cd /opt/clipsvalorant/deploy && docker compose logs -f
```

Watch for `clipsvalorant UI listening on 0.0.0.0:8080` from the app and a
certificate line from Caddy. Then `Ctrl-C` — the containers keep running.

---

## 8. Guard against reclamation, and check the whole chain

Oracle may **reclaim an Always Free instance it considers idle**: over a
continuous 7-day window, 95th-percentile CPU under 20%, network under 20%,
and (Arm shapes only) memory under 20%. All of those must be true at once, so
defeating any one is enough — and a clip finder nobody uses for a week meets
all three.

`keepalive.sh` fetches the site hourly over its public hostname, and refreshes
the DNS record if you went the DuckDNS route. That is a genuine end-to-end
health check which happens to satisfy the policy — it exercises DNS, Caddy,
the certificate and the app, so a failed renewal shows up in a log instead of
in a friend's complaint.

```bash
sudo cp /opt/clipsvalorant/deploy/keepalive.sh /usr/local/bin/clipsvalorant-keepalive && sudo chmod +x /usr/local/bin/clipsvalorant-keepalive
```

**Use the systemd timer, not cron.** This image ships without the `cron`
package, and `crontab -` fails *silently* on it — so the obvious one-liner
leaves you with no reclamation guard and no error saying so. This file told
you to run that one-liner for a day before anyone noticed.

```bash
sudo cp /opt/clipsvalorant/deploy/clipsvalorant-keepalive.{service,timer} /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now clipsvalorant-keepalive.timer
```

Check it is actually scheduled — an installed timer that is not running looks
identical to one that is, until seven idle days pass:

```bash
systemctl list-timers clipsvalorant-keepalive.timer
```

Run it once by hand to prove everything works end to end:

```bash
/usr/local/bin/clipsvalorant-keepalive
```

`healthz: 200` means DNS, both firewall layers, the certificate and the app
are all correct. It writes to `/var/log/clipsvalorant-keepalive.log`, and that
log is worth knowing about: when the machine went down it recorded
`WARNING: the site did not answer 200` at the top of two consecutive hours and
a 200 again when it came back, which is the whole outage without anyone
watching. (A failed check logs the code as `000000` rather than `000` — the
curl format string and the fallback both print one. Cosmetic.)

Then open your `SITE_HOST` in a browser and run a scan — and let it finish,
because for the first time nothing will interrupt it at five minutes.

---

## Deploying a change later

```bash
cd /opt/clipsvalorant && git pull && sudo systemctl restart clipsvalorant
```

The unit rebuilds the image, so that is the whole deploy.

**This only works because `/opt/clipsvalorant` is a git checkout.** It was not
one for the first day of this machine's life — the code had been copied up by
hand, so `git pull` answered `not a git repository`, and every deploy was a
file written over SSH with nothing anywhere to say whether the box and the
repository still agreed. If you rebuild this machine, clone it; do not copy
it.

Expect **about half a minute** for a code change. The Dockerfile installs
dependencies from `pyproject.toml` before it copies any source, so a Python
edit reruns only the last two layers. Measured on this machine, changing one
line of `web.py`: **31s**, against 243s and 249s for the same kind of change
before the layers were reordered.

Changing `pyproject.toml` reinstalls onnxruntime and opencv and costs **320s**
here, measured the same day. That is the real price of this shape, and it is
now paid only when dependencies actually move.

The site answers **502 for a few seconds** during a restart, while Caddy is
already up and the app is still importing onnxruntime. It clears itself and
is not worth investigating; check again before you go looking.

Note that a restart also **drops a scan in progress** — the queue lives
in memory and nothing resumes. Deploy when nobody is mid-scan, or fix the
resumability first.

---

## The gotchas, in one place

| Trap | What happens | Avoid it by |
|---|---|---|
| "Upgrade to Pay As You Go" | Free allowances start billing | Never click it |
| Arm shape above 2 OCPU / 12 GB | Silently billable | Set exactly 2 and 12 |
| Only opening the VCN security list | Site unreachable, no obvious reason | Do the iptables step too |
| No public IPv4 assigned | No inbound, and no outbound without paid NAT | Keep the IP — it is free here |
| Home region picked carelessly | Permanent; adds latency across 9,000 calls | Choose near you at signup |
| Boot volumes over 200 GB total | Billable | 50 GB is plenty |
| Idle for 7 days | Instance reclaimed | Install the keepalive **timer** |
| Installing the keepalive as cron | No guard at all, silently — this image has no `cron` | Use the systemd timer |
| `CLIPS_PASSWORD` left empty | Anyone spends your API quota | Set it before sharing the URL |
| Losing the `caddy_data` volume | A new certificate on every restart, then rate-limited | Don't `docker compose down -v` |

---

## What is still worth fixing in the code

Independent of hosting, and not done yet:

- **A scan keeps no progress.** Interrupt it at match 60 and all 60 are
  discarded. The `last_resolved_at` and `resolve_attempts` columns already
  track exactly what resuming needs — they are what produced the timings
  quoted at the top of this file.
- **`TYPICAL_SCAN_S`** is now 800 rather than 210, so the queue stops
  promising 3.5 minutes for ~13.5 minutes of work.
