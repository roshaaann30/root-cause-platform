import numpy as np
import torch

from ml.experiments.gnn import GATRanker, GraphSAGERanker
from ml.experiments.prep import episode_cube, episode_sample
from ml.gnn.models import graph_nll
from ml.gnn.train import Ranker, TrainConfig, train_ranker
from ml.simulation.dataset import SplitConfig, generate_split


def test_models_produce_one_score_per_node():
    x = torch.randn(5, 8)
    ei = torch.tensor([[0, 1, 1], [1, 2, 3]])
    for m in (GraphSAGERanker(8, hidden=16), GATRanker(8, hidden=16)):
        assert m(x, ei).shape == (5,)


def test_listwise_loss_decreases_when_root_scored_higher():
    batch = torch.tensor([0, 0, 0])
    y = torch.tensor([False, True, False])
    assert graph_nll(torch.tensor([0.0, 5.0, 0.0]), batch, y) < graph_nll(
        torch.tensor([0.0, 0.0, 5.0]), batch, y
    )


def test_training_beats_chance_and_roundtrips(tmp_path):
    eps = generate_split(SplitConfig("t", 5, 6, 8, 10, 6, 0))
    samples = [episode_sample(e, episode_cube(e)) for e in eps]
    ranker, info = train_ranker(samples[:28], samples[28:], TrainConfig(epochs=15, patience=15, hidden=32))
    assert info["best_val_mrr"] > 0.4  # random MRR on ~9 nodes is ~0.3
    p = ranker.predict_proba(samples[0])
    assert np.isclose(p.sum(), 1.0, atol=1e-5)
    ranker.save(tmp_path / "m.pt")
    again = Ranker.load(tmp_path / "m.pt")
    assert np.allclose(again.predict_proba(samples[0]), p, atol=1e-6)
