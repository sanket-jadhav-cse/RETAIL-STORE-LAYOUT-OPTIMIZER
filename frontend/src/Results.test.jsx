import { render, screen, within } from "@testing-library/react";
import { expect, it } from "vitest";
import { ResultsScreen } from "./Results";

it("renders each stored report rationale verbatim and handles an unavailable one", () => {
  const base = {
    product_a: "A",
    product_b: "B",
    name_a: "Apples",
    name_b: "Bread",
    support: 0.2,
    confidence_a_b: 0.6,
    confidence_b_a: null,
    lift: 1.5,
  };
  const explanations = [
    "Distinctive stored rationale: seasonal display check, direction A only.",
    "Second pair has its own explanation; inspect fragile packaging.",
  ];
  const items = [
    { ...base, rank: 1, rationale: explanations[0] },
    { ...base, rank: 2, product_a: "C", rationale: explanations[1] },
    { ...base, rank: 3, product_a: "D", rationale: "  " },
  ];
  render(
    <ResultsScreen
      screen={5}
      run={{ min_support: 0.02, min_confidence: 0.5, min_lift: 1 }}
      result={{ recommendations: { items, total: 3 } }}
      page={1}
      setPage={() => {}}
      search=""
      setSearch={() => {}}
      support={0}
      setSupport={() => {}}
      confidence={0}
      setConfidence={() => {}}
      lift={0}
      setLift={() => {}}
      sort="lift"
      setSort={() => {}}
    />,
  );
  const rows = screen.getAllByRole("row").slice(1);
  expect(within(rows[0]).getByText(explanations[0]).textContent).toBe(explanations[0]);
  expect(within(rows[1]).getByText(explanations[1]).textContent).toBe(explanations[1]);
  expect(within(rows[2]).getByText("Rationale unavailable for this recommendation.")).toBeInTheDocument();
  expect(screen.queryByText(/Review for merchandising/)).not.toBeInTheDocument();
  expect(within(rows[0]).getByText("Apples")).toBeInTheDocument();
  expect(within(rows[0]).getByText("1.500")).toBeInTheDocument();
});
