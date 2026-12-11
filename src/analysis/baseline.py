"""Evaluating the existing jeepney networks with this study's objectives.

Methodology 3.6 compares the Pareto front against the networks that are in
service today, which means the existing networks have to be scored by the same
code that scores GA output. That is what this module does: it imports the
objective functions from :mod:`genetic_algorithm.fitness` rather than keeping a
copy, so a change to an objective moves the baseline with it.

All three objectives are computed. ``Z_user`` needs the stop graph, the HRSL
population frame and the city name (which selects the rail stations that count as
OD points). :func:`evaluate_city` supplies all three; a bare
:func:`evaluate_network` call without them reports :data:`MISSING` rather than
guessing.
"""
import random
import statistics

from config.config import MAX_DEGREE, STOP_COST, STOP_SIZES

from genetic_algorithm.fitness import (
    compute_external_connectivity, compute_internal_connectivity,
    compute_redundancy, compute_robustness, compute_vulnerability,
    efficiency_inputs, fitness_capex_cost, fitness_network_efficiency,
    eda_fitness_user_cost, get_network_coverage, normalize_vul_rob,
    road_reference)

from analysis.descriptive import describe_network
from analysis.original_network import (
    build_road_reference, count_transport_amenities, load_original_network)
from analysis.overlap import overlap_profile, stop_class_profile

MISSING = "not implemented"

#: Seeded so the published baseline can be reproduced. ``compute_robustness``
#: removes stops with an unseeded ``random.choice`` and keeps only one such
#: draw, so without this the reported figure moves every run -- on Makati it
#: was seen to swing between 0.74 and 0.88.
SEED = 42

#: How many extra robustness draws to take, purely to report the spread. The
#: real fix is for ``compute_robustness`` to average over repetitions itself;
#: until it does, this at least makes the sensitivity visible.
ROBUSTNESS_REPEATS = 30

#: Component names reported for every network, in the order they are shown.
COMPONENTS = ("Coverage", "Internal Connectivity", "External Connectivity",
              "Vulnerability", "Robustness", "Redundancy")


def directed_coverage(road_graph, arcs, edge_len):
    """Share of allowed road length covered, counting each direction separately.

    The IRSG stop graph splits the two directions of a road at different stop
    nodes, so the GA's ``get_network_coverage`` already counts each direction
    on its own there. On the existing network's road graph the same function
    merges the two directions. This puts both on the directed basis so their
    coverage can be compared.
    """
    from config.config import FILTER_OPTIONS

    def allowed(highway):
        if isinstance(highway, list):
            return any(h in FILTER_OPTIONS for h in highway)
        return highway in FILTER_OPTIONS

    allowed_arcs = {}
    for u, v, data in road_graph.edges(data=True):
        if data.get("junction") is None and allowed(data.get("highway")):
            allowed_arcs[(u, v)] = data.get("length", 0.0)
    total = sum(allowed_arcs.values())
    covered = sum(edge_len[frozenset(arc)] for arc in arcs if arc in allowed_arcs)
    return 0.0 if total <= 0 else covered / total


def robustness_spread(network, adjacency, repeats=ROBUSTNESS_REPEATS):
    """Robustness over repeated random-failure draws.

    One draw is what the objective function reports, and on a small network one
    draw is noisy, so the baseline also carries the mean and spread.

    ``adjacency`` is the sparse matrix from :func:`efficiency_inputs`, built
    once by the caller. Each draw copies it internally, so passing it in costs
    nothing and rebuilding it 30 times would.
    """
    draws = []
    for _ in range(repeats):
        value, q_c = compute_robustness(network.graph, adjacency)
        draws.append(normalize_vul_rob(value, q_c))
    return {
        "Robustness Mean": statistics.mean(draws),
        "Robustness SD": statistics.stdev(draws) if len(draws) > 1 else 0.0,
        "Robustness Min": min(draws),
        "Robustness Max": max(draws),
        "Robustness Draws": repeats,
    }


def evaluate_network(network, weights, total_potential_transport_nodes,
                     total_network_distance, allowed_edge, edge_len,
                     seed=SEED, repeats=ROBUSTNESS_REPEATS,
                     graph_of_stops=None, population_gdf=None, city=None,
                     catchment_m: float = 500.0):
    """Score one network on every objective.

    Returns a flat dict: the efficiency objective and its six raw components,
    the CapEx objective, the spread of the one stochastic component, and the
    user cost objective with its diagnostics.

    ``Z_user`` needs three extra inputs beyond the network itself -- the stop
    graph, the HRSL population frame, and the city name that selects which rail
    stations count as OD points. When any is missing the key is set to
    :data:`MISSING` rather than guessed at.
    """
    # The objective functions no longer hand back the components they
    # combined, so the raw figures are read from the component functions
    # directly. The composite still comes from the objective function itself,
    # never recomputed here, so the two cannot drift apart.
    #
    # Those components each take precomputed structures now, and they have to
    # be the same ones the objective builds or the parts would not add up to
    # the whole. ``efficiency_inputs`` is the function the objective itself
    # calls, so there is one definition of them rather than two.
    if seed is not None:
        random.seed(seed)
    efficiency = fitness_network_efficiency(
        network, weights, total_potential_transport_nodes,
        total_network_distance, allowed_edge, edge_len)

    route_stops, arcs, adjacency = efficiency_inputs(network, edge_len)

    vulnerability, q_c_vul = compute_vulnerability(network.graph, adjacency)

    # Re-seeded so this draw is the same one the objective used.
    #
    # compute_robustness removes stops with an unseeded random.choice, and it
    # is the only consumer of `random` inside fitness_network_efficiency --
    # coverage, both connectivity terms, vulnerability and redundancy are all
    # deterministic. So seeding immediately before each of the two calls makes
    # them draw the same sample.
    #
    # Without this the reported Robustness is a different draw from the one
    # folded into Z_efficiency, and the column does not add up: Makati read
    # 0.531 against a weighted sum of 0.551. A panelist with a calculator
    # finds that in about a minute.
    if seed is not None:
        random.seed(seed)
    robustness, q_c_rob = compute_robustness(network.graph, adjacency)

    result = {
        "Z_efficiency": efficiency,
        "Coverage": get_network_coverage(
            total_network_distance, allowed_edge, edge_len, arcs),
        "Internal Connectivity": compute_internal_connectivity(
            network, route_stops),
        "External Connectivity": compute_external_connectivity(
            network, total_potential_transport_nodes, route_stops),
        "Vulnerability": normalize_vul_rob(vulnerability, q_c_vul),
        "Robustness": normalize_vul_rob(robustness, q_c_rob),
        "Redundancy": compute_redundancy(edge_len, arcs),
    }

    if graph_of_stops is not None:
        directed = directed_coverage(graph_of_stops, arcs, edge_len)
        result["Coverage (directed)"] = directed
        result["Z_efficiency (directed coverage)"] = efficiency + (
            weights["w_cov"] * (directed - result["Coverage"]) / sum(weights.values()))

    if graph_of_stops is not None and population_gdf is not None and city is not None:
        user_cost, user_details = eda_fitness_user_cost(
            network, graph_of_stops, population_gdf,
            catchment_m=catchment_m, city=city, return_details=True)
        result["Z_user"] = user_cost
        result["Z_user Mean Min"] = user_details.get("mean_min")
        result["Z_user Mean Generalised Min"] = user_details.get("mean_generalised_min")
        result["Z_user Mean Changes"] = user_details.get("mean_changes")
        # Reach here is not the same measure as "Reachable Stop Pairs" above.
        # That one walks the route graph alone; this one is over the composed
        # layer, where a short walk between nearby stops is allowed, so it is
        # the higher of the two wherever the walk bridges a gap the routes
        # leave. Taguig is the case that matters: 24% on the graph, 46% here.
        result["Z_user Reach"] = user_details.get("reach")
        result["Z_user Unreachable Pairs"] = user_details.get("n_unreachable")
        # What an unreachable pair is charged: the worst generalised cost seen
        # on a reachable pair, plus one transfer penalty. Where reach is low
        # this is most of what Z_user is made of, so it is reported rather
        # than left inside the objective.
        result["Z_user Penalty Min"] = user_details.get("penalty_min")
        result["Z_user OD Nodes"] = user_details.get("n_od")
        result["Z_user Rail OD Nodes"] = user_details.get("n_rail_od")
    else:
        user_cost = None
        result["Z_user"] = MISSING
        result["Z_user Mean Min"] = MISSING
        result["Z_user Mean Generalised Min"] = MISSING
        result["Z_user Mean Changes"] = MISSING
        result["Z_user Reach"] = MISSING
        result["Z_user Unreachable Pairs"] = MISSING
        result["Z_user Penalty Min"] = MISSING
        result["Z_user OD Nodes"] = MISSING
        result["Z_user Rail OD Nodes"] = MISSING

    # Reads the config values explicitly now that the objective takes them as
    # arguments. The GA passes the same three through its hyperparameters, so
    # a run that overrides them scores stops differently from this baseline --
    # worth checking before comparing a run against this column.
    result["Z_CapEx (PHP)"] = fitness_capex_cost(
        network, STOP_COST, STOP_SIZES, MAX_DEGREE)
    result.update(robustness_spread(network, adjacency, repeats))

    return result


def ga_stop_graph(city):
    """The IRSG stop graph the city's GA run was scored on."""
    import pickle
    from pathlib import Path

    from config.config import N_NETWORKS, N_ROUTES, STOP_MIN, WALKING_DISTANCES, WD_TO_USE
    from utils.route_utils import make_run_tag

    tag = make_run_tag(WALKING_DISTANCES[WD_TO_USE], STOP_MIN, N_ROUTES[city], N_NETWORKS)
    path = (Path(__file__).resolve().parents[2] / "data" / "initial_route_sets"
            / city / f"{city}_stops{tag}.pkl")
    with open(path, "rb") as f:
        return pickle.load(f)


def ga_transport_denominator(city):
    """``N_e`` exactly as the GA computed it: transport stops in its stop graph."""
    return road_reference(ga_stop_graph(city))[3]


def evaluate_city(city, weights, descriptive=True):
    """Load a city's existing network and score it.

    ``descriptive`` adds the structural statistics; it is the slow part, since
    it walks every stop pair for the diameter and centrality measures.
    """
    import pandas as pd
    from analysis.catchment import POPULATION_DIR

    network, stop_graph = load_original_network(city)
    # Fitness uses the GA's road rules (FILTER_OPTIONS, junctions skipped) via
    # the same function the GA calls. The EDA's own reference, which also
    # allows residential roads, is kept for the descriptive overlap figures.
    allowed_edge, edge_len, total_network_distance, _ = road_reference(stop_graph)
    eda_edge_len = build_road_reference(stop_graph)[2]
    # N_e is a city constant. The GA took it from the IRSG stop graph, so the
    # baseline takes the same number rather than the raw amenity count.
    total_potential_transport_nodes = ga_transport_denominator(city)
    population_gdf = pd.read_csv(
        POPULATION_DIR / f"{city.lower()}-population-polygon.csv")

    row = {"City": city}
    if descriptive:
        row.update(describe_network(network))

    row["Allowed Road Length (km)"] = total_network_distance / 1000
    row["N_e (GA transport stops)"] = total_potential_transport_nodes
    row["N_e (raw transport amenities)"] = count_transport_amenities(city)
    row.update(evaluate_network(
        network, weights, total_potential_transport_nodes,
        total_network_distance, allowed_edge, edge_len,
        graph_of_stops=stop_graph, population_gdf=population_gdf, city=city))
    row.update(overlap_profile(network, eda_edge_len))
    row.update(stop_class_profile(network))
    return row


def baseline_table(cities, weights, descriptive=True):
    return [evaluate_city(city, weights, descriptive) for city in cities]
