# Warehouse Mission Center

This is a single-page operator interface for the FastAPI warehouse backend. It does not contain a fixed warehouse, fixed robot count, fixed package count, or fixed package destination.

## Run

From the project root:

```powershell
py -3.11 -m uvicorn app.main:app --reload
```

In a second terminal:

```powershell
cd frontend
npm install
npm run dev
```

Open `http://localhost:5173`.

## Use

1. Enter the warehouse name, width, height, random seed, shelf ratio, robot count, package count, charging-station count, and maximum charge target. Use `100` for a full charge or any lower limit you want to test.
2. Click **Create warehouse**. The backend generates the operational locations and saves them in SQLite.
3. Choose a package and robot for normal work. For urgent work, choose **Urgent delivery** and the planner automatically selects the available robot with the highest battery.
4. Click **Create safe plan**. The sentence can say “deliver the selected package to my friend at (4, 5)”; the selected package and robot are sent separately as authoritative IDs. The screen automatically runs the backend safety check.
5. Click **Start all automatic movement**. Every ready mission advances together in a backend warehouse tick, one cell every 1.5 seconds. You can create another mission while the first is moving; it joins the next tick. Robots cannot overlap; a blocked robot pauses, tries a new A* route, and continues when safe.
6. The live map and obstacle controls are visible together. Click a cell, then block, clear, restrict, or open it. The old route is dotted orange and the revised route is solid teal. Route-change reasons appear briefly in the top popup.
7. Robot and package status, package creation, and **Reset simulation** are on the same page. Reset returns robots to starting cells at 100% battery, clears temporary map changes, and returns packages to `READY`.
   New packages need only a reference and pickup cell; enter the delivery destination later in the mission instruction. Weight and sender metadata use backend defaults.
8. Use **Switch warehouse** to move between saved warehouses. Each warehouse keeps its own SQLite state and state version.
9. To test charging, choose a robot in the live-change controls, enter `5` in **Set battery %**, and click **Apply battery**. At or below `10%`, the backend calculates A* energy to the nearest reachable charger, charges to the warehouse target, removes the completed charge stop, and resumes delivery without a charging loop.
