from fione.engine import threshold

# 6 rows of the positive class, 4 of the other
ROC = {"threshold": [1.0, 0.8, 0.5, 0.2], "fpr": [0.0, 0.0, 0.25, 1.0], "tpr": [0.0, 0.5, 1.0, 1.0]}


def points():
    return threshold.points(ROC["threshold"], ROC["fpr"], ROC["tpr"], positives=6, negatives=4)


def test_points_count_the_rows_of_each_outcome():
    assert [(p.threshold, p.tp, p.fp, p.fn, p.tn) for p in points()] == [
        (1.0, 0, 0, 6, 4),
        (0.8, 3, 0, 3, 4),
        (0.5, 6, 1, 0, 3),
        (0.2, 6, 4, 0, 0),
    ]


def test_the_profit_of_a_point_sums_its_rows_values():
    assert points()[2].profit(tp=10, fp=-5, fn=-2, tn=1) == 60 - 5 + 3


def test_best_is_the_most_profitable_point_and_the_highest_threshold_on_a_tie():
    assert threshold.best(points(), tp=1, fp=-1, fn=0, tn=0) == 2
    assert threshold.best(points(), tp=1, fp=-10, fn=0, tn=0) == 1
    assert threshold.best(points(), tp=0, fp=0, fn=0, tn=0) == 0


def test_at_is_the_lowest_stored_threshold_not_below_the_asked_one():
    assert threshold.at(points(), 0.6) == 1
    assert threshold.at(points(), 0.5) == 2
    assert threshold.at(points(), 0.0) == 3
    assert threshold.at(points(), 0.9) == 0  # above every score: nothing is predicted positive
    assert threshold.at(points(), 1.0) == 0
