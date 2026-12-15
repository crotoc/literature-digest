def test_privacy_policy_is_public_and_says_what_is_accessed(client):
    response = client.get("/privacy", follow_redirects=False)
    assert response.status_code == 200
    assert "drive.file" in response.text and "不会出售" in response.text and "撤销授权" in response.text
