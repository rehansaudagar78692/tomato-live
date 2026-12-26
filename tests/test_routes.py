from app.routes import compatible, estimate, plan


def test_batching_and_eta():
    a = {"id": 1, "plat": 0, "plng": 0, "lat": 0, "lng": 0.01, "status": "READY", "rider_id": "r"}
    b = {**a, "id": 2, "lng": 0.012}
    far = {**b, "lng": -0.12}
    assert compatible((0, 0), a, b)
    assert not compatible((0, 0), {**a, "lng": 0.1}, far)
    dist, arrivals = plan((0, 0), [a, b])
    assert 1300 < dist < 1400
    assert arrivals[1][0] < arrivals[2][0]
    assert estimate(a, None, [a]) is None
    assert estimate({**a, "status": "DELIVERED"}, None, []) == 0
