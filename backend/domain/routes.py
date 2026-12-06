"""Assemble ferry network, dock dictionary, travel question and waitlist API slices."""

from fastapi import APIRouter

from domain import alias_routes, network, travel_routes, waitlist_routes

router = APIRouter()
for feature in (
    network.router,
    alias_routes.router,
    travel_routes.router,
    waitlist_routes.router,
    waitlist_routes.sailing_router,
):
    router.include_router(feature)
