"""Scores the NSGA-II final populations with the same code as the EDA baseline.

Every final network is re-scored with the current objective functions, on the
IRSG stop graph its run used, so the three cities and the existing network
share one basis. Z_user is the main reason for this: the Manila and Taguig runs
were made with ``JEEP_SPEED_KPH = 18`` before it was changed to 9 (commit
a419ed4), so their stored Z_user is not comparable with Makati's or the
baseline's. The stored values are kept beside the re-scored ones.

Run from ``src/``::

    uv run python -m analysis.results
"""
import pickle
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from pymoo.util.nds.non_dominated_sorting import NonDominatedSorting

from analysis.baseline import evaluate_network, ga_stop_graph
from analysis.catchment import POPULATION_DIR
from analysis.original_network import ROOT
from config.config import FITNESS_WEIGHTS
from genetic_algorithm.fitness import road_reference

CITIES = ("Makati", "Manila", "Taguig")
RUN_TAG = "cov20_int10_ext10_vul20_rob20"

#: The final population of each city's run. Makati's is the 2,360-generation
#: run from commit 3b6bbee; ``final_networks/ths_final_Makati`` predates the
#: current fitness code (it still carries ``fitness_score_components``).
FINAL = {
    "Makati": ROOT / "data/ga_checkpoints" / f"GA_final_Makati_{RUN_TAG}.pkl",
    "Manila": ROOT / "data/ga_checkpoints/final_networks" / f"ths_final_Manila_{RUN_TAG}.pkl",
    "Taguig": ROOT / "data/ga_checkpoints" / f"GA_final_Taguig_{RUN_TAG}.pkl",
}

#: Budget each run was given (THS-ST2 slides, Algorithm Configuration).
MAX_BUDGET = {"Makati": 200e6, "Manila": 500e6, "Taguig": 150e6}

#: Jeepney speed each run's stored Z_user was computed with.
RUN_JEEP_KPH = {"Makati": 9.0, "Manila": 18.0, "Taguig": 18.0}

OUT_DIR = ROOT / "data" / "results"
PLOT_DIR = ROOT / "plots" / "results"

KEEP = ("Z_efficiency", "Z_efficiency (directed coverage)", "Coverage",
        "Coverage (directed)", "Internal Connectivity",
        "External Connectivity", "Vulnerability", "Robustness", "Redundancy",
        "Z_user", "Z_user Mean Generalised Min", "Z_user Mean Changes",
        "Z_user Reach", "Z_user OD Nodes", "Z_CapEx (PHP)")


def load_run(city):
    with open(FINAL[city], "rb") as f:
        payload = pickle.load(f)
    return payload["best_population"], payload["hv_history"]


def score_population(city):
    """One row per final network, re-scored, plus the values the run stored."""
    networks, _ = load_run(city)
    graph = ga_stop_graph(city)
    allowed_edge, edge_len, total_distance, n_transport = road_reference(graph)
    population = pd.read_csv(POPULATION_DIR / f"{city.lower()}-population-polygon.csv")

    rows = []
    for index, network in enumerate(networks):
        scored = evaluate_network(
            network, FITNESS_WEIGHTS, n_transport, total_distance,
            allowed_edge, edge_len, repeats=1, graph_of_stops=graph,
            population_gdf=population, city=city)
        row = {"City": city, "Network": index,
               "Routes": len(network.routes),
               "Lines": len({route.line_id for route in network.routes}),
               "Stops": network.graph.number_of_nodes(),
               "Stored Z_user": float(network.fitness_score[0]),
               "Stored Z_CapEx": float(network.fitness_score[1]),
               "Stored Z_efficiency": float(network.fitness_score[2])}
        row.update({key: scored[key] for key in KEEP})
        rows.append(row)

    frame = pd.DataFrame(rows)
    objectives = np.column_stack([frame["Z_user"], frame["Z_CapEx (PHP)"],
                                  -frame["Z_efficiency"]])
    frame["Rank"] = 1 + NonDominatedSorting().do(objectives, return_rank=True)[1]
    frame["Within Budget"] = frame["Z_CapEx (PHP)"] <= MAX_BUDGET[city]
    return frame


def summarise(scores, baseline):
    """Baseline against the rank-1 networks, per city."""
    columns = {
        "Z_efficiency": "Z_efficiency (directed coverage)",
        "Coverage": "Coverage (directed)",
        "Internal Connectivity": "Internal Connectivity",
        "External Connectivity": "External Connectivity",
        "Vulnerability": "Vulnerability", "Robustness": "Robustness",
        "Redundancy": "Redundancy",
        "Z_CapEx (M PHP)": "Z_CapEx (PHP)",
        "Z_user (B person-min)": "Z_user",
        "Mean trip (min)": "Z_user Mean Generalised Min",
        "Changes per trip": "Z_user Mean Changes",
        "Pairs reachable": "Z_user Reach",
    }
    scale = {"Z_CapEx (M PHP)": 1e-6, "Z_user (B person-min)": 1e-9}
    rows = []
    for city in CITIES:
        front = scores[(scores["City"] == city) & (scores["Rank"] == 1)]
        base = baseline.loc[city]
        record = {"City": city, "Front size": len(front),
                  "Baseline stops": int(base["Stops"]),
                  "GA stops (median)": float(front["Stops"].median())}
        for label, column in columns.items():
            k = scale.get(label, 1.0)
            record[f"{label} | baseline"] = float(base[column]) * k
            record[f"{label} | GA median"] = float(front[column].median()) * k
            record[f"{label} | GA best"] = float(
                (front[column].min() if label.startswith(("Z_CapEx", "Z_user", "Mean trip", "Changes"))
                 else front[column].max())) * k
        rows.append(record)
    return pd.DataFrame(rows).set_index("City")


def plot_hv(path):
    fig, axes = plt.subplots(1, 3, figsize=(10, 2.8))
    for ax, city in zip(axes, CITIES):
        _, hv = load_run(city)
        ax.plot(np.arange(len(hv)), hv, color="#1f4e79", linewidth=1.2)
        ax.set_title(f"{city} ({len(hv):,} generations)", fontsize=10)
        ax.set_xlabel("generation")
        ax.grid(alpha=0.3)
    axes[0].set_ylabel("hypervolume")
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=300)
    plt.close(fig)


def plot_fronts(scores, baseline, path):
    """Z_CapEx against Z_efficiency, coloured by mean trip time.

    Z_efficiency here uses directed coverage for every network, the basis on
    which the baseline and the GA output can be compared.
    """
    eff = "Z_efficiency (directed coverage)"
    fig, axes = plt.subplots(1, 3, figsize=(10, 3.2))
    trips = scores["Z_user Mean Generalised Min"]
    lo, hi = trips.min(), max(trips.max(), baseline["Z_user Mean Generalised Min"].max())
    for ax, city in zip(axes, CITIES):
        city_scores = scores[scores["City"] == city]
        rest = city_scores[city_scores["Rank"] > 1]
        front = city_scores[city_scores["Rank"] == 1]
        ax.scatter(rest["Z_CapEx (PHP)"] / 1e6, rest[eff], s=10,
                   c="lightgrey", label="dominated")
        points = ax.scatter(front["Z_CapEx (PHP)"] / 1e6, front[eff],
                            s=22, c=front["Z_user Mean Generalised Min"],
                            cmap="viridis_r", vmin=lo, vmax=hi,
                            edgecolor="black", linewidth=0.3, label="rank 1")
        base = baseline.loc[city]
        ax.scatter(base["Z_CapEx (PHP)"] / 1e6, base[eff], marker="*",
                   s=140, c=[base["Z_user Mean Generalised Min"]], cmap="viridis_r",
                   vmin=lo, vmax=hi, edgecolor="red", linewidth=1.0,
                   label="existing")
        ax.axvline(MAX_BUDGET[city] / 1e6, color="red", linestyle="--",
                   linewidth=0.8, label="budget")
        ax.margins(y=0.08)
        ax.set_title(city, fontsize=10)
        ax.set_xlabel("Z_CapEx (PHP million)")
        ax.grid(alpha=0.3)
    axes[0].set_ylabel("Z_efficiency")
    axes[0].legend(fontsize=7, loc="center right")
    fig.subplots_adjust(wspace=0.38)
    bar = fig.colorbar(points, ax=axes, fraction=0.02, pad=0.01)
    bar.set_label("mean trip (min)")
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=300, bbox_inches="tight")
    plt.close(fig)


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    baseline = pd.read_csv(ROOT / "data/eda/original_network_baseline.csv").set_index("City")
    scores = pd.concat([score_population(city) for city in CITIES], ignore_index=True)
    scores.to_csv(OUT_DIR / "final_population_scores.csv", index=False)

    summary = summarise(scores, baseline)
    summary.to_csv(OUT_DIR / "baseline_vs_front.csv")

    runs = pd.DataFrame([{
        "City": city,
        "Generations": len(load_run(city)[1]),
        "HV initial": load_run(city)[1][0],
        "HV final": load_run(city)[1][-1],
        "Run jeep speed (kph)": RUN_JEEP_KPH[city],
        "Max budget (M PHP)": MAX_BUDGET[city] / 1e6,
    } for city in CITIES]).set_index("City")
    runs.to_csv(OUT_DIR / "run_summary.csv")

    plot_hv(PLOT_DIR / "hv_history.png")
    plot_fronts(scores, baseline, PLOT_DIR / "pareto_fronts.png")
    with pd.option_context("display.width", 200, "display.max_columns", 50):
        print(runs.T)
        print(summary.T)


if __name__ == "__main__":
    main()
