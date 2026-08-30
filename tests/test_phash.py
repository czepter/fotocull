import numpy as np

from fotocull.technical import hamming, phash


def _bild(seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    base = rng.integers(0, 255, (64, 96), dtype=np.uint8)
    return np.kron(base, np.ones((4, 4), dtype=np.uint8))


def test_phash_abstaende():
    """Design, Abschnitt 12: identisch -> 0, um 1 px verschoben -> unter 8,
    anderes Motiv -> ueber 20."""
    a = _bild(1)
    assert hamming(phash(a), phash(a)) == 0
    assert hamming(phash(a), phash(np.roll(a, 1, axis=1))) < 8
    assert hamming(phash(a), phash(_bild(99))) > 20
