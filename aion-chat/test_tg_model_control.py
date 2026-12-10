"""Isolated local route controller tests, no network."""
import pytest
from fastapi import HTTPException
import tg_model_control as c

@pytest.fixture(autouse=True)
def state(tmp_path,monkeypatch):
    monkeypatch.setattr(c,"DB",tmp_path/"local.db")

def test_read_and_unconnected_selection_do_not_create_database():
    assert c.view("aion")["state"]=="not_connected"
    with pytest.raises(HTTPException) as error:
        c.select("aion","primary","one",0)
    assert error.value.status_code==409
    assert not c.DB.exists()

def test_selection_receipt_and_actor_isolation():
    assert c.poll("aion",{"primary":["one","two"],"backup":["three"]},-1)["route"]=="default"
    assert c.view("aion")["state"]=="pending"
    c.select("aion","primary","two",0)
    assert c.view("aion")["state"]=="pending"
    assert c.poll("aion",{"primary":["one","two"],"backup":["three"]},1)["model"]=="two"
    assert c.view("aion")["state"]=="received"
    assert c.view("connor")["state"]=="not_connected"
    with pytest.raises(HTTPException):
        c.select("aion","backup","three",0)
    c.poll("aion",{"primary":["one"]},1)
    assert c.view("aion")["state"]=="invalid_selection"
    assert c.view("aion")["model"]=="two"
    c.select("aion","default","",1)
    assert c.view("aion")["state"]=="pending"

def test_stale_inventory_not_selectable(monkeypatch):
    now=[1000.]
    monkeypatch.setattr(c.time,"time",lambda:now[0])
    c.poll("ai3",{"primary":["one"]},0)
    now[0]+=181
    assert c.view("ai3")["state"]=="stale"
    with pytest.raises(HTTPException) as error:
        c.select("ai3","primary","one",0)
    assert error.value.status_code==409
    assert c.view("ai3")["revision"]==0

@pytest.mark.parametrize("available",[{"other":["x"]},{"primary":["x\n"]},{"primary":[]},{"primary":[False]}])
def test_bad_inventory_rejected(available):
    with pytest.raises(HTTPException):
        c.poll("aion",available,-1)
    assert not c.DB.exists()
