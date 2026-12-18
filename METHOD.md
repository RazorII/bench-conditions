# Method

What `bench_conditions.py` checks, how to set a Mac up for a run, and what each field in a `conditions` block means. The numbers here are the ones in the code (`GATE`, `BUSY_CPU`, `BACKGROUND_CPU`, `LOW_PRIORITY`); this page describes version 0.1.10.

## A clean run

A run is clean when all of these hold:

1. It started cool and idle: the check below passed before the run (`start.gate.met`).
2. The Mac was on mains power throughout: at the end, and in every sample during the run. A charger pulled for a few minutes in the middle counts; a tool that pauses on battery and carries on afterwards would otherwise hide it.
3. Low Power Mode was off.
4. The run had a scheduling priority above 20. A job launchd starts without a `ProcessType` runs at 20, and there macOS keeps multi-threaded work on the smaller cores, so a parallel workload runs slower than it does from Terminal (priority 31).
5. No other account was logged in when the run ended, at the Mac or in a terminal.
6. The process list could be read in every sample. Inside a sandbox (`sandbox-exec`, even a profile that only denies the network), macOS won't start `/bin/ps`, so nothing below could be checked; `wrap`, `gate` and `background` then refuse to start.
7. Other processes weren't busy in more than 10 % of the samples. A sample is busy when every process other than the tool and the recorder together use more than 8 % of the Mac's CPU, the most the whole Mac may use when it counts as idle (below). In cores that scales with the Mac: 1.44 of 18, 0.64 of 8. So the background work of an idle Mac never counts, and neither does one daemon's short burst; sustained work beside the tool does. Up to 0.1.7 a sample was busy when any single other process used 20 % of one core, which an idle 18-core Mac reached in about 10 % of its samples.
8. None of Apple's heavy background jobs (below) averaged 10 % of a core or more over the run.

A run that isn't clean still gets its block, with `clean` false and each reason in `not_clean`. Timings, energy and memory figures should be published only from clean runs.

## Cool and idle

Before the run, the recorder watches the Mac in windows of 180 seconds until one whole window passes all of these:

- The chip's temperature is at most 45 °C. With a reader that gives the hottest sensor (`die_max_c`), that is what is checked; with one that gives only an average (`die_avg_c`), the average is checked, and the rule recorded with the result says so. Without a reader the temperature isn't checked, and the rule says that too.
- The fans run at 1500 rpm or less, when the reader gives a fan speed.
- Thermal pressure is nominal.
- The whole Mac uses 8 % of its CPU or less in at least 95 % of the samples. A daemon working for a few seconds (Spotlight, a job launchd starts) doesn't hold the start back; work that lasts does. The temperature, fan, pressure and load checks still hold in every sample, so a burst that warms the chip still counts. Up to 0.1.7 it had to hold in every sample.
- The 1- and 5-minute load averages stay under the number of CPU cores divided by 4.5, or under 2.5 when that is higher (4.0 on an 18-core Mac). macOS counts threads waiting on the disk in the load average, so a fixed limit is too low for a Mac with many cores.
- Each of Apple's heavy background jobs uses less than 10 % of one core, on average over the window.
- The process list can be read in every sample.
- The Mac is on mains power in every sample.

It waits up to the time you give it (`--gate` or `max_wait`, in seconds). The last window becomes the idle baseline, whether it passed or not, and the block records the rule as applied, whether it passed, how long it waited and what kept it from passing (`start.gate`).

## Apple's heavy background jobs

These run for minutes to hours, above all after a macOS update or a large import. Photos analysis and the model work also use the GPU and the Neural Engine, which a CPU share doesn't count, and on a Mac with many cores one busy process is a few percent of the whole CPU, so the CPU limit alone lets them through. The list holds every program that launchd starts for a background task Apple marks resource-intensive (`ResourceIntensive` in its launchd file), as macOS 27.3 has them. Many of those tasks wait until the Mac is on mains power and nobody has used it for a while, which is what an unattended run looks like, so one can start after the gate has passed. The gate can't see it coming; the run then isn't clean, and the block names the job. Analytics reporting, for one, is set to repeat every 24 hours, so when it spoils a run, run it again once it has finished. The recorder names them by process:

| Job | Processes |
|---|---|
| Spotlight indexing | mds, mds_stores, mdworker, mdworker_shared, mdbulkimport, corespotlightd, hybridsearchd, spotlightknowledged, spotlightknowledged.updater |
| Photos analysis | mediaanalysisd, photoanalysisd, visualintelligenced, photolibraryd |
| Apple Intelligence model work | ANECompilerService, TGOnDeviceInferenceProviderService, knowledgeconstructiond, intelligencetasksd |
| App suggestions learning | duetexpertd |
| Apple analytics reporting | signpost_reporter |

`bench_conditions.py background` exits 0 when none of them is running.

## Before a run

1. Connect the Mac to power and turn Low Power Mode off.
2. Log out of every other account on the Mac, including terminal and SSH logins.
3. Quit the apps you don't need for the run.
4. If Time Machine is backing up, stop it with `tmutil stopbackup`, and start it again after the run with `tmutil startbackup --auto`. A backup can still start during the run; if it uses 20 % of a core or more, it shows up as a busy process.
5. Start the run from Terminal, not as a launchd job (rule 4 above).
6. Let the recorder wait for the Mac to be cool and idle (`--gate 5400`).
7. Run it outside any sandbox (rule 6 above). To time a sandboxed command, put the sandbox inside `wrap`: `wrap --out conditions.json -- sandbox-exec -f profile.sb your-command`.

## What it reads

Everything except the sensor reader comes from macOS itself, without root. The recorder samples every 2 seconds (`--interval`).

| Reading | Source |
|---|---|
| CPU use of the whole Mac | the kernel's tick counters (`host_statistics`), compared between samples |
| GPU use | `ioreg`: the GPU's `Device Utilization %` |
| Load average | `os.getloadavg()` |
| Thermal pressure | `notifyutil -g com.apple.system.thermalpressurelevel` |
| Memory, swap, memory pressure | `vm_stat`, `sysctl vm.swapusage`, `sysctl kern.memorystatus_vm_pressure_level` |
| Other processes, background jobs, the tool's resident memory | `ps -A` |
| The tool's memory footprint | `proc_pid_rusage` (`ri_phys_footprint`) for each of the tool's processes: the memory Activity Monitor shows, which counts what a process dirtied, compressed or wired, and not the clean pages of files it mapped |
| Other accounts | `who`: the accounts logged in, other than the one running the recorder (under `sudo`, the account that ran `sudo`). macOS keeps a few background processes running for every account, logged in or not, so a count of accounts with processes would be wrong. |
| Power, battery, Low Power Mode, Energy Mode | `pmset -g batt`, `pmset -g` |
| Lid | `ioreg`: `AppleClamshellState` |
| Scheduling priority | `ps -o pri=` |
| The machine | `sysctl`, `system_profiler SPHardwareDataType`, `sw_vers`, `ioreg` |
| Chip temperature, fans, system power | the sensor reader |

## Sensor readers

A sensor reader is a command (`--sensors`, or the `BENCH_CONDITIONS_SENSORS` environment variable) that samples for a few seconds and prints one JSON object, or a CSV header and one row. It may give any of these, and a field it doesn't give reads "not recorded":

| Field | Meaning |
|---|---|
| `die_max_c` | the hottest chip temperature sensor, °C |
| `die_avg_c` | the average of the chip temperature sensors, °C |
| `ssd_max_c` | the hottest SSD sensor, °C |
| `fan_max_rpm` | the fastest fan, rpm |
| `system_w` | the whole Mac's power draw, W |

The command is split into words as a shell would split it, but runs without a shell, so quote a path that has spaces. During the run it is called again as soon as it returns, in a thread of its own. A reader that fails is counted (`sensors.failed_reads`) and tried again after one interval.

The built-in reader, `bench_conditions.py macmon`, runs `macmon pipe` for 3 seconds (`--window`), one sample a second, and gives:

- `die_avg_c`: the hotter of macmon's CPU and GPU sensor averages, averaged over the samples. macmon gives no hottest-sensor reading, so it never gives `die_max_c`.
- `fan_max_rpm`: the fastest fan in any sample, left out on a Mac without fans.
- `system_w`: the mean of macmon's `sys_power`, left out when that reads 0.

Readers don't all read the same sensors, so compare temperatures only between runs whose `sensors.source` is the same. Checked beside a second reader on two Macs, macmon's temperature was within about a degree of that reader's die sensors at idle, but up to 24 °C above their hottest under load, because it follows the CPU cores' own sensors. Its power and fan readings agreed within a few percent.

## The block

| Field | What it holds |
|---|---|
| `schema` | 1 |
| `recorder`, `recorder_version` | `bench_conditions.py` and its version |
| `machine` | model, name, chip, CPU cores by type, GPU cores, memory in GB, macOS version and build, free disk in GB |
| `setup` | power (`AC` or `battery`), battery charge and state, Energy Mode, Low Power Mode, lid, nice value, scheduling priority, `other_accounts`, Python version, hours since boot |
| `start` | `time`: when the run started, with its UTC offset; `gate`: the cool-and-idle check (`rule`, `met`, `waited_s`, `why_not`), or null without one |
| `idle_before` | the idle baseline, in the same shape as `run` |
| `run` | the run itself, below |
| `sensors` | `source`: which reader it was; `failed_reads`; `last_failure`: the last error, if any |
| `work` | the amounts of work you gave (`--work`) |
| `clean`, `not_clean` | whether the run was clean, and each reason it wasn't |
| `command_rc` | the command's exit code (`wrap` only) |
| `extra` | anything you passed to `result(extra=...)` |

`run` and `idle_before` hold:

| Field | What it holds |
|---|---|
| `seconds`, `samples`, `sensor_samples` | how long, and how many readings of each kind |
| `cpu_pct`, `gpu_pct`, `load` | use of the whole Mac and the 1-minute load average |
| `die_max_c`, `die_avg_c`, `ssd_max_c`, `fan_rpm`, `system_w` | the sensor reader's readings |
| `thermal_pressure` | the highest level, and the seconds spent above nominal |
| `memory` | the peak memory footprint of the recorder's process tree, as Activity Monitor counts it (`tool_peak_footprint_gb`, in GiB), and its peak resident memory (`tool_peak_rss_gb`, in GiB, which also counts the files the tool mapped, such as a model's weights) (both: with `wrap`, your command and everything it starts; in Python, also every process `also` names and what each one starts), the least free memory, swap used at the end and how much it grew, and the highest memory pressure. With `also`: the most of the processes it named running in one sample (`extra_roots`), and the samples in which the function failed (`extra_roots_failed`), where the tool's figures miss them |
| `others` | the busiest other process's CPU (`max_cpu_pct`), the share of the Mac's CPU all other processes used together (`total_pct`), the share of samples in which that was busy (`busy_share`), the rule as applied on this Mac (`rule`), the names of other processes that used 20 % of one core or more in a sample, which explain a busy run but don't make one on their own (`busy`; a busy interpreter such as Python, node or a shell is named with the file name of the script it runs, as `Python (build.py)`, read from the process's own arguments, so the record says what ran; a published block holds only their count), and the samples in which the process list couldn't be read (`unread_samples`) |
| `background` | for each of Apple's heavy background jobs seen: its average share of one core, and its busiest process |
| `power` | the samples taken on battery (`battery_samples`) and about how long that was (`battery_s`), and the samples in which the power source couldn't be read (`unread_samples`) |
| `energy` | `run` only: the energy the Mac used during the run (`total_wh`), the part above the idle baseline (`over_idle_wh`), and both per unit of work (`per`, to four significant digits); "not recorded" without a power reading |

A reading over several samples gives its average (`avg`), its highest value (`max`) and its 95th percentile (`p95`). The page table (`table()`) works out the energy per unit of work from `total_wh` and the block's `work`, so a block from 0.1.8 or before, whose `per` was rounded to three decimals, reads right too. For a run that isn't clean it shows no energy per unit of work and no peak memory. `total_wh` is the run's mean system power times its length, and `over_idle_wh` uses the mean power above the idle baseline's mean.

## The published form

The block above is for the person who ran the benchmark. A run file that is published holds `public(block)` instead, marked `"published": "reduced"`:

- `start.time` becomes `start.date`: the date only, with no time of day or UTC offset.
- `others.busy` becomes `others.busy_count`, a count without names. Apple's background jobs keep their names under `background`.
- `ambient` and `ambient_failure`, which only a block from 0.1.8 or before holds, are dropped.
- In a block from 0.1.8 or before, `run.energy.per` is worked out again from `total_wh`, `over_idle_wh` and `work`, since those versions rounded it to three decimals. Its memory figure stays the resident memory those versions recorded.
- `sensors.last_failure` is dropped, since an error message can hold a local path.

`check --public` refuses a block that still holds any of these, or a home folder path anywhere in its text.
