# RailSolver

Trip-time calculator for high-speed rail along freeway medians, existing rail corridors and new lines.

to do - make a way to optimize geometries automatically, simulate timetables and determine location of passing loops, calculate max line capacity, local-express passing, etc.

## Web interface

```
cd ~/Documents/railsim
python3 -m railsim.server          # opens http://127.0.0.1:8765/
```

1. Pick a mode, then click the map. Each click adds a point, and the leg to it uses the selected mode:
   - **Freeway median**: put two points on a highway. The tool fetches driving directions A→B and B→A (OSRM) and averages the two carriageways.
   - **Existing rail**: clicks snap to the nearest OpenRailwayMap line, and a popup shows the line's name and top speed. The route follows the track (A* over OSM rail, so it never turns more than 35° at a junction). The simulation uses the lower of the line's posted top speed and the speed its curves allow.
   - **New line**: click points like a measuring tool. Straight lines are joined by circular curves. The radius is chosen automatically from the fastest train's top speed, or you can set it per leg.
2. You can change any leg's mode in the side panel, and set a speed limit, cant or radius for it. Ticking "stop" on a waypoint adds a station with a dwell time.
3. **Simulate** shows each train's time, speed along the line (map colours and chart) and the most restrictive curves (red dots). Hovering over the chart shows that position on the map.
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

The files cover the CR400AF, Avelia Liberty and American Pioneer 220. All figures are approximations from public sources; the schema is documented in `trains/CR400AF.xml`. To add a train, copy one of these files and edit it.

## Data sources / limits

Public keyless services: OSRM demo server, Open-Meteo / OpenTopoData, and Overpass (OpenStreetMap = OpenRailwayMap's data). Responses are cached in `~/.cache/railsim`. The public Overpass servers are often overloaded; if rail snapping or routing fails, try again or set `RAILSIM_OVERPASS` to another server. `RAILSIM_OSRM` points at your own OSRM.
