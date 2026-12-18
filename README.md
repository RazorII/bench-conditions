# bench-conditions

`bench_conditions.py` records the conditions a benchmark ran under on a Mac: the machine, its power setup, how hot the chip was, whether the fans were spinning and what else was running. It returns one `conditions` block for the run file, and says whether the run was clean: it started cool and idle, and nothing else competed for the Mac while it ran. A timing from a run that wasn't clean says more about the state the Mac was in than about the software, so only clean runs should be published.

It is one file, uses only the standard library and needs no root. [METHOD.md](METHOD.md) has the clean rule, every field in the block and where each reading comes from.

## What you need

- A Mac with Apple silicon to record. The script is made for it. Reading a block (`public()`, `table()`, `check()`) works on any system, Windows included.
- Python 3.9 or newer. The system Python, `/usr/bin/python3`, works; the Command Line Tools install it (`xcode-select --install`).
- For the chip's temperature, the fans and system power, a sensor reader (see [Sensor readers](#sensor-readers)). Without one those fields read "not recorded", and the cool-and-idle check uses the other readings.

## Add it to your project

Copy `bench_conditions.py` into your project unchanged, for example as `scripts/bench_conditions.py`. Every block names the version that wrote it (`recorder_version`), so a copy that matches a version here byte for byte keeps that field true. To update, copy the newer file over it.

## Record a run

On the command line, `wrap` waits for the Mac to be cool and idle, runs your command and writes the block:

```
python3 scripts/bench_conditions.py wrap --out conditions.json --gate 5400 \
    --sensors "python3 scripts/bench_conditions.py macmon" -- ./run-my-benchmark
```

`--gate 5400` waits up to 90 minutes for a 3-minute window in which the Mac is cool and idle, and that window becomes the idle baseline. Without `--gate`, it takes a 3-minute idle baseline (`--idle`, in seconds) without checking it. `--work pages=250` gives the amount of work done, so with a power reading the block shows the energy per page, and `--series run.csv` writes every sample. `wrap` exits with your command's exit code.

In Python:

```python
from bench_conditions import Recorder

rec = Recorder(sensors="python3 scripts/bench_conditions.py macmon")
rec.wait_until_cool(max_wait=5400)      # its last window becomes the idle baseline
with rec:                               # samples in threads while the run goes
    run_the_benchmark()
block = rec.result(work={"pages": 250})
if not block["clean"]:
    print("not clean:", "; ".join(block["not_clean"]))
```

If your tool starts a server detached, in its own session, that server isn't a child of your process, so the recorder would count it as another busy process and leave its memory out. Pass `also`, a function with no arguments that returns the server's process IDs: `Recorder(..., also=lambda: server_pids())`. It is called on every sample, so a server that starts or restarts during the run is followed, and each process it names counts as your tool's, together with everything that process starts. The block then says how many were found (`run.memory.extra_roots`).

## Check and publish

The block keeps everything it read, for the person who ran it. Before it goes into a run file you publish, reduce it:

```
python3 scripts/bench_conditions.py public run.json           # rewrites the block in place (--out FILE to write elsewhere)
python3 scripts/bench_conditions.py check --public run.json   # exits 0 when the block can be published
```

Both take a block on its own or a run file that holds one under `"conditions"`. `public` keeps the date and drops the time of day and the UTC offset, turns the names of other busy processes into a count, drops failure messages, which can hold local paths. Apple's background jobs keep their names. A home folder path in text you passed in yourself, such as `--sensors-label`, is left for you to fix: `public` says where it is and exits 1.

In Python, `public(block)` returns the reduced copy, `check(block, public=True)` lists what is wrong with it, and `table(block, "your tool")` gives the Markdown table a benchmarks page shows under a run.

## Sensor readers

The chip's temperature, the fans and system power come from a separate command, a reader. A reader samples for a few seconds and prints one JSON object, or a CSV header and one row, with any of `die_avg_c`, `die_max_c`, `ssd_max_c`, `fan_max_rpm` and `system_w`. Pass it with `--sensors`, or set `BENCH_CONDITIONS_SENSORS`.

`bench_conditions.py` has one built in. It runs [macmon](https://github.com/vladkens/macmon), which reads these sensors without root:

```
brew install macmon
python3 scripts/bench_conditions.py macmon     # prints one reading
```

macmon gives the average of the CPU's sensors and of the GPU's, not the hottest single sensor. The reader takes the hotter of the two averages as `die_avg_c`, and the cool-and-idle check then checks that average and says so in its rule. It reads the JSON that macmon 0.12.3 writes.

## Tests

```
python3 -m unittest discover -s tests
```

They use made-up readings, need no sensor reader and change nothing on the Mac. CI runs them on macOS, with the system Python and with the newest Python 3, and runs the `Anywhere` tests, which import the module and read and draw a block, on Windows.

## Licence

MIT, see [LICENSE](LICENSE).
