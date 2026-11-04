# HeatAdapt public documentation findings

Scope: public first-party HeatAdapt/Eleflex pages only. These pages describe the HeatAdapt product generally; I found no Bosch-hosted HeatAdapt data/API specification. Bosch appears as a supported heat-pump brand, and model-specific control capabilities vary.

## Publicly described schedule and price data

- HeatAdapt says its web app exposes daily heating schedules and an overview/graph of dynamic electricity prices alongside the schedule. The Eleflex product page says this graph includes hourly electricity prices with network charges, and that savings based on the applied schedule are also shown. [Eleflex HeatAdapt product page](https://eleflex.ai/en/)
- The official HeatAdapt site presents an example schedule with one row per hour containing a time, a price in ct/kWh, and an operating-state label. It calls the example historical day-ahead prices for the Netherlands and says displayed prices exclude VAT. This is an example, not a data/API contract. [HeatAdapt example schedule](https://www.heatadapt.eu/)
- Public pages say the schedule inputs include day-ahead spot prices for the user's price area, location-based weather forecasts, building/heat-pump characteristics, and optionally solar production forecasts. Pages also mention grid tariffs/fees as an input. [HeatAdapt example and inputs](https://www.heatadapt.de/en), [Eleflex scheduling factors](https://eleflex.ai/en/docs/how-does-heatadapt-calculate-heating-schedule/)
- Eleflex says schedules are created for each day, using market prices and weather; the number of high-cost reduction hours depends on weather, and control behavior varies by heat-pump model. [Eleflex schedule factors](https://eleflex.ai/en/docs/how-does-heatadapt-calculate-heating-schedule/), [Eleflex how it works](https://eleflex.ai/en/docs/how-does-heatadapt-control-heat-pumps/)

## Update timing and horizon

- HeatAdapt's German official page says it retrieves day-ahead prices via Wi-Fi every evening for the next day, then plans the heating schedule. [HeatAdapt German page](https://www.heatadapt.de/)
- Eleflex's public pricing page promises automatic daily updates of electricity prices. [Eleflex pricing](https://eleflex.ai/en/pricing/)
- The official HeatAdapt example labels the prices day-ahead; these sources describe a next-day/day-ahead horizon. They do not specify an exact publication/update clock, API refresh cadence, historical retention, or a forward horizon beyond the next day. [HeatAdapt example](https://www.heatadapt.eu/)

## Legend and operating-state semantics

- The official HeatAdapt example legend lists **Preheat**, **Normal**, **Limit**, and **PV surplus**. The corresponding sample rows use text labels “Increased operation,” “Normal operation,” and “Consumption limited.” It does not publicly define PV-surplus display rendering in the sample text. [HeatAdapt example](https://www.heatadapt.eu/)
- Eleflex documentation explicitly defines graph colors: red = consumption restricted during peak hours; green = increased consumption by preheating space and/or the hot-water tank; blue = heat pump in normal mode. [Eleflex schedule logic](https://eleflex.ai/en/docs/how-do-i-configure-heating-schedule-logic/)
- Eleflex's product page also says green bars indicate preheating (for example, domestic hot water production), while red hours indicate heating is limited or restricted to avoid peak prices. [Eleflex HeatAdapt product page](https://eleflex.ai/en/)
- The public pages describe these as operational categories, not necessarily literal commands or identical behavior for every Bosch model. HeatAdapt says control options vary by model and use manufacturer-provided inputs such as SG-Ready/Smart Grid or EVU. [HeatAdapt FAQ](https://www.heatadapt.eu/)

## Bosch-specific boundary

HeatAdapt's Bosch compatibility page lists compatible Bosch families and describes peak-price control for some models, but does not define a separate Bosch schedule payload, price schema, or app legend. [HeatAdapt Bosch compatibility](https://www.heatadapt.nl/compatibility/bosch-dynamic-price-optimisation)
