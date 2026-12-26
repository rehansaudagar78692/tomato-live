"""Create a trusted operator, rider or restaurant from the application host."""

import argparse
import asyncio
import getpass

from app.auth import hasher
from app.core import engine, one
from app.locations import Point


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=["admin", "restaurant", "rider"])
    parser.add_argument("login")
    parser.add_argument("--lat", type=float, default=28.6139)
    parser.add_argument("--lng", type=float, default=77.209)
    parser.add_argument("--capacity", type=int, choices=range(1, 11), default=2)
    args = parser.parse_args()
    pt = Point(lat=args.lat, lng=args.lng)
    password = getpass.getpass("New password (10-128 characters): ")
    if not 10 <= len(password) <= 128 or not 3 <= len(args.login) <= 120:
        parser.error("Check login and password lengths")
    async with engine.begin() as c:
        row = await one(
            c,
            "INSERT INTO users(role,login,password,capacity,lat,lng) VALUES(:r,:l,:p,:n,:lat,:lng) RETURNING id",
            r=args.role,
            l=args.login,
            p=hasher.hash(password),
            n=args.capacity,
            **pt.model_dump(),
        )
        print(row["id"])
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
