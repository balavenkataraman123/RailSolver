# RailSolver

Trip-time calculator for high-speed rail along freeway medians, existing rail corridors and new lines.

to do - make a way to optimize geometries automatically, simulate timetables and determine location of passing loops, calculate max line capacity, local-express passing, etc.

## Web interface

```
cd ~/Documents/railsim
python3 -m railsim.server          # opens http://127.0.0.1:8765/  (--port N, --no-browser)
```

Four pages, linked from the bar at the top:

- **Corridor**: place and build the line (below). The route is kept in the browser between visits.
- **Trains & simulation**: pick up to 6 trains (high-speed trainsets, commuter multiple units, your consists and
  custom trains), adjust any parameter, and see the details: comparison table, speed/elevation/power/energy along
  the line, time–distance, tractive effort vs resistance, time spent accelerating/cruising/braking, a timetable and
  the restrictive curves. The built corridor is cached (`~/.cache/railsim/alignments`), so re-simulating is quick.
- **Consist maker**: a locomotive-hauled train from North American vehicles in `trains/vehicles/north_america.xml`
  (P42DC, P32AC-DM, Dash 8-32BWH, ACS-64, Charger SC-44, MP40PH-3C, F40PH-2D, F59PH, LRC; Amfleet I, Horizon,
  Viewliner II, Superliner I, BiLevel, Venture, LRC and VIA HEP-1 coaches). Mass, seats, power after head-end power,
  Davis resistance and top speed are worked out per vehicle (`railsim/consist.py`).
- **Custom train**: describe a train from its parameters (optionally a tractive-effort curve), save it or download
  it as a `trains/*.xml` file.

`general.xml` (created on first start) holds the overall settings (snap distance to rail, cant, smoothing, design
speed, passenger mass, ...) plus your train data: parameter adjustments, consists and custom trains.

1. Pick a mode, then click the map. Each click adds a point, and the leg to it uses the selected mode:
   - **Freeway median**: put two points on a highway. The tool fetches driving directions A→B and B→A (OSRM) and averages the two carriageways.
   - **Existing rail**: clicks snap to the nearest OpenRailwayMap line, and a popup shows the line's name and top speed. The route follows the track (A* over OSM rail, so it never turns more than 35° at a junction). The simulation uses the lower of the line's posted top speed and the speed its curves allow.
   - **New line**: click points like a measuring tool. Straight lines are joined by circular curves. The radius is chosen automatically from the fastest train's top speed, or you can set it per leg.
2. You can change any leg's mode in the side panel, and set a speed limit, cant or radius for it. Ticking "stop" on a waypoint adds a station with a dwell time.
3. **Build corridor** shows the line, its elevation, the speed its geometry allows and the tightest curves. Then go to
   **Trains & simulation**.
4. **Export XML** saves the route in the same format the command line reads.

Map layers: OSM, Esri satellite (handy for checking medians), and OpenRailwayMap infrastructure and max-speed overlays.

## Command line

```
python3 -m railsim -t trains/*.xml --from 36.0405,-115.1845 --to 34.1017,-117.5697 --mode median \
    --stop 34.4265,-117.3880,120,Hesperia --out output/lv
python3 -m railsim -t trains/CR400AF.xml --route myroute.xml
python3 -m railsim --help
```

This writes a summary, a CSV profile per train, a GeoJSON alignment and a PNG plot.

## Model

- Speed limit = min(train top speed, line/posted speed, curve speed), where curve speed is √(R·g·(cant + cant deficiency)/1500 mm). Each limit holds until the whole train has passed it.
- Acceleration comes from tractive effort (force- and power-limited) minus Davis resistance, grade and curve resistance (Röckl). Braking is at the train's service rate.
- Curve radius is measured from the smoothed centreline (`--smooth`, `--curvature-span`). Grades come from DEM elevation (Open-Meteo, falling back to OpenTopoData), with options to follow the ground, cut/fill to a maximum grade, or run flat.

## Trains (`trains/*.xml`)

The files cover the CR400AF (8 and 16 cars), Avelia Liberty and American Pioneer 220, plus two commuter EMUs (Caltrain Stadler KISS, SEPTA Silverliner V). All figures are approximations from public sources; the schema is documented in `trains/CR400AF.xml`. To add a train, copy one of these files and edit it.

## Data sources / limits

Public keyless services: OSRM demo server, Open-Meteo / OpenTopoData, and Overpass (OpenStreetMap = OpenRailwayMap's data). Responses are cached in `~/.cache/railsim`. The public Overpass servers are often overloaded; if rail snapping or routing fails, try again or set `RAILSIM_OVERPASS` to another server. `RAILSIM_OSRM` points at your own OSRM.
