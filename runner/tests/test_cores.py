"""How many cores are in use on the host by work that is not the runner's own (cores.py, vap-oq6f.58).

Every reading here is a fixture: /proc/stat is text the tests write, the clock is one they move,
and a container's CPU time is a number they set. Nothing reads this machine's own load.
"""

from __future__ import annotations

import pytest

from vapula_runner import cores

ID = "3f" * 32      # a container id as `docker create` prints it


class Host:
    """A host whose counters the test moves: /proc/stat, the clock, the runner's own CPU time,
    and the runner's runs with the CPU time of their containers."""

    def __init__(self, count=12):
        self.count, self.at = count, 1000.0
        self.busy = self.idle = 0
        self.iowait = 5000
        self.own = 0.0
        self.runs = []          # (run id, cpus, container id) as Service.own_containers gives them
        self.used = {}          # container id -> CPU seconds, or absent where it cannot be read
        self.text = True
        self.meter = cores.Elsewhere(lambda: list(self.runs), clock=lambda: self.at, stat=self.stat,
                                     usage=self.used.get, own=lambda: self.own)

    def stat(self):
        if not self.text:
            return None
        lines = [f"cpu  {self.busy} 0 0 {self.idle} {self.iowait} 0 0 0 0 0"]
        lines += [f"cpu{number} 1 0 0 1 0 0 0 0 0 0" for number in range(self.count)]
        return "\n".join(lines + ["intr 12 0 0", "ctxt 99", "btime 1794700000", "procs_running 3", ""])

    def tick(self, seconds, in_use):
        """*seconds* pass with *in_use* cores busy, over all the work on the host."""
        self.at += seconds
        spent = round(in_use * seconds * 100)
        self.busy += spent
        self.idle += round(self.count * seconds * 100) - spent

    def sample(self):
        return self.meter.sample()


# --- /proc/stat ----------------------------------------------------------------

def test_the_aggregate_line_is_read_as_busy_and_total_time_and_the_cores_are_counted():
    text = ("cpu  10132153 290696 3084719 46828483 16683 0 25195 40 175628 0\n"
            "cpu0 1393280 32966 572056 13343292 6130 0 17875 0 23933 0\n"
            "cpu1 1335498 32440 388760 13427031 2466 0 2710 0 22400 0\n"
            "cpu2 1335498 32440 388760 13427031 2466 0 2710 0 22400 0\n"
            "intr 199292 2 3 0 0\nctxt 1990473\nbtime 1062191376\nprocesses 2915\n")
    # Busy: user, nice, system, irq, softirq and steal. Guest time is already in user. Waiting
    # for a disk is not a core in use.
    busy = 10132153 + 290696 + 3084719 + 0 + 25195 + 40
    assert cores.parse_stat(text) == (busy, busy + 46828483 + 16683, 3)
    # A kernel that gives the first four columns only.
    assert cores.parse_stat("cpu  10 0 5 85\ncpu0 10 0 5 85\n") == (15, 100, 1)


@pytest.mark.parametrize("text", [
    None, "", "nothing here\n", "cpu  1 2 3\ncpu0 1 2 3\n", "cpu  1 2 x 4\ncpu0 1 2 3 4\n",
    "cpu  1 2 3 4 5 6 7 8\n",                   # no line for any one core
    "cpu  -1 2 3 4\ncpu0 1 2 3 4\n", "cpu0 1 2 3 4\n"])
def test_text_that_is_not_proc_stat_gives_nothing(text):
    assert cores.parse_stat(text) is None


def test_the_file_is_read_whole_or_not_at_all(tmp_path):
    path = tmp_path / "stat"
    path.write_text("cpu  10 0 5 85\ncpu0 10 0 5 85\n")
    assert cores.parse_stat(cores.read_stat(str(path))) == (15, 100, 1)
    assert cores.read_stat(str(tmp_path / "missing")) is None
    assert cores.read_stat(str(tmp_path)) is None           # a directory: unreadable, not an error


# --- the measurement -----------------------------------------------------------

def test_a_first_sample_has_nothing_to_compare_and_says_only_the_cores():
    host = Host(12)
    host.busy, host.idle = 5_000_000, 9_000_000         # since boot: says nothing of now
    assert host.sample() == (12, None)
    host.tick(5, 10)
    assert host.sample() == (12, 10.0)


def test_cores_in_use_is_the_busy_share_times_the_cores():
    host = Host(16)
    host.sample()
    for in_use, expected in ((0, 0.0), (16, 8.0), (4, 6.67)):       # each the mean of what was seen so far
        host.tick(5, in_use)
        assert host.sample() == (16, expected)


def test_one_spike_or_one_quiet_second_does_not_flip_it():
    host = Host(12)
    host.sample()
    for _ in range(5):
        host.tick(5, 1.2)
        host.sample()
    host.tick(5, 12)                        # five seconds of everything busy, in thirty
    assert host.sample() == (12, 3.0)
    quiet = Host(12)
    quiet.sample()
    for _ in range(5):
        quiet.tick(5, 10)
        quiet.sample()
    quiet.tick(1, 0)                        # a heartbeat asked for early finds one quiet second
    assert quiet.sample() == (12, 9.62)


def test_what_is_older_than_thirty_seconds_is_forgotten():
    host = Host(12)
    host.sample()
    for _ in range(6):
        host.tick(5, 10)
        assert host.sample() == (12, 10.0)
    seen = []
    for _ in range(6):
        host.tick(5, 0)
        seen.append(host.sample()[1])
    assert seen == [8.33, 6.67, 5.0, 3.33, 1.67, 0.0]
    # A long gap between two samples (the controller was away) is one span, and the last one.
    host.tick(120, 3)
    assert host.sample() == (12, 3.0)


def test_a_counter_that_goes_backwards_is_a_span_left_out_and_not_a_reading():
    host = Host(12)
    host.sample()
    host.tick(5, 9)
    assert host.sample() == (12, 9.0)
    host.at += 5
    host.busy -= 4000                       # the kernel's counter went back
    assert host.sample() == (12, 9.0)       # what was known stands; nothing is made of this span
    host.tick(5, 3)                         # ... and the next span is measured from the new values
    assert host.sample() == (12, 6.0)
    # Time that does not move, or a total that does not, is no span either.
    assert host.sample() == (12, 6.0)
    host.at += 5
    assert host.sample() == (12, 6.0)
    # Waiting for a disk can go back by itself: the busy share is never above the whole host.
    host.tick(5, 12)
    host.iowait -= 300
    assert host.sample() == (12, 8.0)


def test_where_proc_stat_cannot_be_read_nothing_is_said_and_nothing_is_kept():
    host = Host(12)
    host.sample()
    host.tick(5, 9)
    assert host.sample() == (12, 9.0)
    host.text = False
    host.tick(5, 9)
    assert host.sample() is None
    host.text = True
    host.tick(5, 2)
    assert host.sample() == (12, None)      # a first sample again
    host.tick(5, 2)
    assert host.sample() == (12, 2.0)


def test_a_host_that_gains_or_loses_cores_starts_over():
    host = Host(12)
    host.sample()
    host.tick(5, 9)
    assert host.sample() == (12, 9.0)
    host.count = 8
    host.tick(5, 4)
    assert host.sample() == (8, None)
    host.tick(5, 4)
    assert host.sample() == (8, 4.0)


# --- the runner's own runs are not other work ----------------------------------

def test_what_a_runs_container_used_is_taken_off():
    host = Host(12)
    host.runs, host.used[ID] = [("r1", 4, ID)], 100.0
    host.sample()
    host.tick(5, 10)
    host.used[ID] += 20.0                   # four cores for five seconds: the run at its limit
    assert host.sample() == (12, 6.0)
    # A run that uses less than it may is taken off for what it used, not for what it may use:
    # the rest of the ten cores is other work, and is said to be.
    host.tick(5, 10)
    host.used[ID] += 2.5
    assert host.sample() == (12, 7.75)      # (6 + 9.5) / 2
    # No run of four cores can have used more than four: a reading that says so is not believed.
    alone = Host(12)
    alone.runs, alone.used[ID] = [("r1", 4, ID)], 0.0
    alone.sample()
    alone.tick(5, 10)
    alone.used[ID] = 500.0
    assert alone.sample() == (12, 6.0)


def test_a_pool_run_using_its_cores_on_an_otherwise_idle_host_reads_as_nothing_in_use():
    host = Host(12)
    host.runs, host.used[ID] = [("r1", 4, ID)], 0.0
    host.sample()
    for _ in range(6):
        host.tick(5, 4.02)                  # the run, and a little of the system
        host.used[ID] += 20.0
        host.sample()
    assert host.sample() == (12, 0.02)


def test_a_container_whose_cpu_time_cannot_be_read_is_taken_off_for_what_it_may_use():
    host = Host(12)
    host.runs = [("r1", 4, ID)]             # no reading for it at all (another cgroup layout)
    host.sample()
    host.tick(5, 10)
    assert host.sample() == (12, 6.0)
    # Never below nothing: three cores busy, four allowed to a run that cannot be measured.
    host.tick(5, 3)
    assert host.sample() == (12, 3.0)       # (6 + 0) / 2


def test_a_run_that_began_or_ended_between_two_samples():
    host = Host(12)
    host.sample()
    host.tick(5, 5)
    host.runs, host.used[ID] = [("r1", 4, ID)], 7.5     # new: all it has used was within the span
    assert host.sample() == (12, 3.5)
    # Its container is gone at the next sample, and with it the count of what it used last: for
    # that span it is taken off for what it was allowed.
    host.tick(5, 9)
    host.runs, host.used = [], {}
    assert host.sample() == (12, 4.25)      # (3.5 + 5) / 2
    host.tick(5, 9)
    assert host.sample() == (12, 5.83)      # (3.5 + 5 + 9) / 3: nothing is taken off any more


def test_two_runs_and_the_runners_own_work_are_all_taken_off():
    host = Host(16)
    other = "7a" * 32
    host.runs, host.used[ID], host.used[other] = [("r1", 4, ID), ("r2", 2, other)], 0.0, 0.0
    host.sample()
    host.tick(10, 12)
    host.used[ID] += 40.0
    host.used[other] += 10.0                # one core of its two
    host.own += 5.0                         # the runner unpacking a snapshot: half a core
    assert host.sample() == (16, 6.5)
    # A clock of the runner's own time that fails takes nothing off and stops nothing.
    host.meter = cores.Elsewhere(lambda: [], clock=lambda: host.at, stat=host.stat, usage=host.used.get,
                                 own=lambda: 1 / 0)
    host.sample()
    host.tick(5, 3)
    assert host.sample() == (16, 3.0)


# --- a container's CPU time, from its cgroup -----------------------------------

@pytest.mark.parametrize("layout", ["system.slice/docker-{}.scope", "docker/{}"])
def test_a_containers_cpu_time_is_read_from_its_cgroup(tmp_path, layout):
    group = tmp_path / layout.format(ID)
    group.mkdir(parents=True)
    (group / "cpu.stat").write_text("usage_usec 12345678\nuser_usec 10000000\nsystem_usec 2345678\n"
                                    "nr_periods 0\nnr_throttled 0\nthrottled_usec 0\n")
    assert cores.container_cpu_seconds(ID, str(tmp_path)) == 12.345678


def test_a_container_without_a_readable_cgroup_has_no_reading(tmp_path):
    assert cores.container_cpu_seconds(ID, str(tmp_path)) is None
    assert cores.container_cpu_seconds(None, str(tmp_path)) is None
    group = tmp_path / "docker" / ID
    group.mkdir(parents=True)
    (group / "cpu.stat").write_text("user_usec 10\nusage_usec many\n")
    assert cores.container_cpu_seconds(ID, str(tmp_path)) is None
    # Only what `docker create` prints is looked for: no other text becomes a path.
    (tmp_path / "cpu.stat").write_text("usage_usec 5\n")
    for name in ("..", "../docker/" + ID, "", ID.upper(), ID[:12], 7):
        assert cores.container_cpu_seconds(name, str(tmp_path / "docker")) is None
