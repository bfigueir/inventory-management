"""
Tests for restocking API endpoints (recommendations and restocking orders).
"""
from datetime import datetime, timedelta

import pytest

import mock_data


@pytest.fixture(autouse=True)
def clear_restocking_orders():
    """Restocking orders live in a module-level list; reset it around every test."""
    mock_data.restocking_orders.clear()
    yield
    mock_data.restocking_orders.clear()


def _all_candidates(client):
    """Recommendations with a budget large enough to include every candidate."""
    response = client.get("/api/restocking/recommendations?budget=1000000")
    assert response.status_code == 200
    return response.json()


class TestDemandForecastPricing:
    """Demand forecasts carry the pricing fields restocking depends on."""

    def test_demand_forecasts_have_cost_and_lead_time(self, client):
        """Test that every forecast has a positive unit cost and lead time."""
        response = client.get("/api/demand")
        assert response.status_code == 200

        for forecast in response.json():
            assert isinstance(forecast["unit_cost"], (int, float))
            assert isinstance(forecast["lead_time_days"], int)
            assert forecast["unit_cost"] > 0
            assert forecast["lead_time_days"] > 0


class TestRestockingRecommendations:
    """Test suite for GET /api/restocking/recommendations."""

    def test_get_recommendations_structure(self, client):
        """Test the recommendation response structure."""
        data = client.get("/api/restocking/recommendations?budget=2000").json()

        for field in ["budget", "total_cost", "remaining_budget", "max_budget", "items"]:
            assert field in data
        assert isinstance(data["items"], list)

        for item in data["items"]:
            for field in ["sku", "name", "quantity", "unit_cost", "line_total", "lead_time_days", "trend"]:
                assert field in item
            assert isinstance(item["quantity"], int)
            assert item["quantity"] >= 1
            assert abs(item["line_total"] - item["quantity"] * item["unit_cost"]) < 0.01

    def test_recommendations_zero_budget(self, client):
        """Test that a zero budget recommends nothing."""
        data = client.get("/api/restocking/recommendations?budget=0").json()
        assert data["items"] == []
        assert data["total_cost"] == 0
        assert data["remaining_budget"] == 0

    def test_recommendations_large_budget_includes_all_candidates(self, client):
        """Test that a large budget includes every candidate and totals max_budget."""
        data = _all_candidates(client)
        assert len(data["items"]) == 8
        assert abs(data["total_cost"] - data["max_budget"]) < 0.01
        assert abs(data["max_budget"] - 4078.88) < 0.01

    def test_recommendations_exclude_decreasing_trend(self, client):
        """Test that decreasing-demand items (MTR-304) are never recommended."""
        data = _all_candidates(client)
        assert all(item["trend"] != "decreasing" for item in data["items"])
        assert "MTR-304" not in [item["sku"] for item in data["items"]]

    def test_recommendations_quantity_covers_demand_gap(self, client):
        """Test that quantity is the forecast gap, with at least one unit."""
        forecasts = {f["item_sku"]: f for f in client.get("/api/demand").json()}
        for item in _all_candidates(client)["items"]:
            forecast = forecasts[item["sku"]]
            gap = forecast["forecasted_demand"] - forecast["current_demand"]
            assert item["quantity"] == max(gap, 1)

    def test_recommendations_priority_order(self, client):
        """Test ordering: increasing trend first, then largest gap, then SKU."""
        skus = [item["sku"] for item in _all_candidates(client)["items"]]
        assert skus == ["FLT-405", "WDG-001", "GSK-203", "BRG-102", "PSU-501", "SNR-420", "CTL-330", "VLV-506"]

    @pytest.mark.parametrize("budget", [50, 500, 1000, 2000, 3000, 4000])
    def test_recommendations_total_within_budget(self, client, budget):
        """Test that the recommended total never exceeds the budget."""
        data = client.get(f"/api/restocking/recommendations?budget={budget}").json()
        total = sum(item["line_total"] for item in data["items"])
        assert total <= budget
        assert abs(data["total_cost"] - total) < 0.01
        assert abs(data["remaining_budget"] - (budget - total)) < 0.01

    def test_recommendations_skip_line_that_does_not_fit(self, client):
        """Test that a line too big for the budget is skipped, not cut short."""
        # FLT-405 costs 937.50; with 1000 the next line (WDG-001, 1875) does not fit,
        # but cheaper stable lines after it still do.
        data = client.get("/api/restocking/recommendations?budget=1000").json()
        skus = [item["sku"] for item in data["items"]]
        assert skus[0] == "FLT-405"
        assert "WDG-001" not in skus
        assert len(skus) > 1

    def test_recommendations_negative_budget(self, client):
        """Test that a negative budget is rejected."""
        response = client.get("/api/restocking/recommendations?budget=-1")
        assert response.status_code == 422

    def test_recommendations_missing_budget(self, client):
        """Test that the budget parameter is required."""
        response = client.get("/api/restocking/recommendations")
        assert response.status_code == 422


class TestRestockingOrders:
    """Test suite for /api/restocking-orders."""

    def test_get_restocking_orders_empty(self, client):
        """Test that no restocking orders exist initially."""
        response = client.get("/api/restocking-orders")
        assert response.status_code == 200
        assert response.json() == []

    def test_create_restocking_order(self, client):
        """Test submitting a restocking order with server-side pricing."""
        payload = {
            "items": [{"sku": "WDG-001", "quantity": 150}, {"sku": "CTL-330", "quantity": 1}],
            "budget": 3000,
        }
        response = client.post("/api/restocking-orders", json=payload)
        assert response.status_code == 201

        order = response.json()
        assert order["status"] == "Submitted"
        assert order["order_number"].startswith("RST-")
        assert order["budget"] == 3000
        assert abs(order["total_cost"] - (150 * 12.5 + 156.0)) < 0.01
        assert len(order["items"]) == 2

    def test_create_restocking_order_lead_time_is_max(self, client):
        """Test that order lead time is the longest item lead time."""
        payload = {
            "items": [{"sku": "GSK-203", "quantity": 10}, {"sku": "CTL-330", "quantity": 1}],
            "budget": 1000,
        }
        order = client.post("/api/restocking-orders", json=payload).json()
        assert order["lead_time_days"] == max(item["lead_time_days"] for item in order["items"])

        submitted = datetime.fromisoformat(order["submitted_date"])
        expected = datetime.fromisoformat(order["expected_delivery"])
        assert expected - submitted == timedelta(days=order["lead_time_days"])

    def test_created_order_appears_in_list_newest_first(self, client):
        """Test that submitted orders are listed newest first."""
        first = client.post("/api/restocking-orders", json={"items": [{"sku": "VLV-506", "quantity": 1}], "budget": 100}).json()
        second = client.post("/api/restocking-orders", json={"items": [{"sku": "PSU-501", "quantity": 2}], "budget": 100}).json()

        orders = client.get("/api/restocking-orders").json()
        assert [o["id"] for o in orders] == [second["id"], first["id"]]
        assert first["order_number"] != second["order_number"]

    def test_create_restocking_order_unknown_sku(self, client):
        """Test that an unknown SKU is rejected with 404."""
        response = client.post("/api/restocking-orders", json={"items": [{"sku": "NOPE-999", "quantity": 1}], "budget": 100})
        assert response.status_code == 404
        assert "unknown sku" in response.json()["detail"].lower()

    def test_create_restocking_order_empty_items(self, client):
        """Test that an order with no items is rejected."""
        response = client.post("/api/restocking-orders", json={"items": [], "budget": 100})
        assert response.status_code == 400

    def test_create_restocking_order_over_budget(self, client):
        """Test that an order above the budget is rejected and not stored."""
        response = client.post("/api/restocking-orders", json={"items": [{"sku": "WDG-001", "quantity": 150}], "budget": 100})
        assert response.status_code == 400
        assert "exceeds budget" in response.json()["detail"]
        assert client.get("/api/restocking-orders").json() == []

    def test_create_restocking_order_invalid_quantity(self, client):
        """Test that a quantity below 1 is rejected."""
        response = client.post("/api/restocking-orders", json={"items": [{"sku": "WDG-001", "quantity": 0}], "budget": 100})
        assert response.status_code == 422

    def test_restocking_orders_do_not_affect_customer_orders(self, client):
        """Test that restocking orders are kept out of /api/orders."""
        before = len(client.get("/api/orders").json())
        client.post("/api/restocking-orders", json={"items": [{"sku": "VLV-506", "quantity": 1}], "budget": 100})
        assert len(client.get("/api/orders").json()) == before


class TestRestockingValidation:
    """Edge-case input validation for restocking endpoints."""

    def test_recommendations_reject_infinite_budget(self, client):
        """Test that an infinite budget is rejected instead of failing serialization."""
        response = client.get("/api/restocking/recommendations?budget=inf")
        assert response.status_code == 422

    def test_recommendations_exact_budget_includes_all(self, client):
        """Test that a budget equal to max_budget selects every candidate."""
        max_budget = _all_candidates(client)["max_budget"]
        data = client.get(f"/api/restocking/recommendations?budget={max_budget}").json()
        assert len(data["items"]) == 8
        assert data["remaining_budget"] == 0

    def test_recommended_order_is_accepted(self, client):
        """Test that a recommendation can be submitted as-is at the same budget."""
        rec = client.get("/api/restocking/recommendations?budget=2900").json()
        payload = {"items": [{"sku": i["sku"], "quantity": i["quantity"]} for i in rec["items"]], "budget": 2900}
        response = client.post("/api/restocking-orders", json=payload)
        assert response.status_code == 201
        assert abs(response.json()["total_cost"] - rec["total_cost"]) < 0.01

    def test_create_restocking_order_duplicate_sku(self, client):
        """Test that the same SKU twice in one order is rejected."""
        payload = {"items": [{"sku": "VLV-506", "quantity": 1}, {"sku": "VLV-506", "quantity": 1}], "budget": 1000}
        response = client.post("/api/restocking-orders", json=payload)
        assert response.status_code == 400

    def test_create_restocking_order_quantity_too_large(self, client):
        """Test that an unreasonably large quantity is rejected."""
        payload = {"items": [{"sku": "VLV-506", "quantity": 1_000_000}], "budget": 1e12}
        response = client.post("/api/restocking-orders", json=payload)
        assert response.status_code == 422
