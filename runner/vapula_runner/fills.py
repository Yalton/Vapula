"""Cache volumes a live run has just made. Two runs filling an empty one break each other
(vap-ifu30), so others wait until that run is closed. In memory only: a restart forgets."""

import threading

_filling: set = set()
_filled = threading.Condition()


def claim(volume: str, mine: set, cancelled: threading.Event) -> bool:
    """Wait until no other run fills *volume*, then add it to *mine*. False: cancelled first.
    Every run claims in name order, so that no two each wait for a cache the other made."""
    with _filled:
        while volume in _filling:
            if cancelled.is_set():
                return False
            _filled.wait(0.1)
        _filling.add(volume)
    mine.add(volume)
    return True


def release(mine: set, *volumes: str) -> None:
    gone = set(volumes or mine)
    with _filled:
        _filling.difference_update(gone)
        mine.difference_update(gone)
        _filled.notify_all()
