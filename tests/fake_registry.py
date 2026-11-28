"""Attrappen-Registry fuer den echten Worker-Prozess (siehe test_install.py)."""

from fotocull.measure.base import Pass


class Fake(Pass):
    name = "aesthetic"
    model_id = "fake-worker"
    columns = ("aesthetic",)
    batch = 2

    def load(self, device):
        pass

    def run(self, images):
        return [{"aesthetic": 7.0}] * len(images)


REG = {"aesthetic": Fake}
