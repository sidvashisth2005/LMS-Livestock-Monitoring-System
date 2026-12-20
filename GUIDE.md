# How it works, so you can explain it

Read this next to the code. Every file also explains itself at the top.

## The whole thing in one minute

> "Farmers notice a sick animal late, often when it stops eating. Our belt measures the animal all the time. A laptop
> compares each animal with normal values and with its own last days, and warns when something is off. A rover can drive
> to the animals and show them on video. And a disease checker turns the signs a farmer sees into likely diseases and what
> to do first."

## One reading's journey

1. The belt reads its sensors all the time. Every 5 seconds it makes one reading (`takeReading` in `main.cpp`).
2. The reading joins a waiting line in the belt. Over Wi-Fi it sends the line to the laptop: `POST /api/belt`.
3. `server.py` checks the key, throws impossible values away (a heart rate of 900), and saves the rest in `lms.db`.
4. The laptop answers "saved". Only now the belt removes the reading. No answer = keep it and try again later.
5. Twice a minute `alerts.py` looks at the saved readings and opens or closes alerts.
6. The open web page asks the server for news every few seconds and redraws itself.

A reading can wait an hour in the belt. The belt has no clock, so it sends "this is 340 seconds old" and the laptop works
out the time.

## The belt

| Part | Measures | Pins on the NodeMCU |
|---|---|---|
| MAX30102 | heart rate, oxygen | SDA D2, SCL D1 |
| GY-521 | movement, steps | SDA D2, SCL D1 (the same two wires) |
| DS18B20 probe | body temperature | yellow D3, red 3V3, black GND, and a 4.7 kΩ resistor between D3 and 3V3 |
| DHT22 | air temperature, humidity | D6 |
| 1.8" display | | CS D8, A0 (DC) D0, SDA D7, SCK D5, RESET to RST, LED to 3V3 |

All of them also need 3V3 and GND. The display's "SDA" is a different kind of wire than the sensors': never put it on D2.

**Heart rate.** The sensor shines light into the skin. With every beat more blood flows in and a little less light comes
back, so the light goes up and down with the heart. We remove the slow changes, then slide the signal along itself. When
it fits again, that shift is the time between two beats. 0.75 seconds between beats = 60 / 0.75 = 80 beats a minute.

**Oxygen (SpO2).** Blood with much oxygen lets red light through differently than blood with little. So we compare the beat
in red light with the beat in infrared light.

**Movement.** Lying still, the sensor feels exactly 1 g, gravity. Movement is how far it is away from 1 g.

**No reading means no number.** When the animal moves too much for a pulse, the display says "measuring" and the laptop
gets nothing. We never fill in a guess. While the air sensor gives nothing, the display shows the town's weather from the
internet, called TEMP instead of AIR, and that is never sent as a measurement.

## The alerts

| Alert | Rule |
|---|---|
| Fever | 39.5 °C or more for 20 minutes; from 40 °C critical |
| Fast heart | 92 beats a minute or more for 20 minutes |
| Low movement | less than 60 % of this animal's usual, over 6 hours: lame or ill? |
| High movement | more than 1.7 times its usual, over 2 hours: maybe in heat |
| Heat stress | THI 72, 79 or 89. THI mixes temperature and humidity: how hot it *feels* to cattle |
| Bad weather | air pressure falls 3 hPa in 3 hours |
| Offline | nothing heard for 10 minutes (belt) or 15 minutes (barn) |

"Usual" = the same hours of the last 3 days of the same animal. So the movement alerts need at least 2 days of data first.

Against false alarms we use the **median** (the middle value) of 20 minutes, so one wild value changes nothing. And an
alert closes a little below its limit, so a value that jumps around the limit doesn't ring again and again.

## The rover

Parts: Raspberry Pi 4 with camera, BrickPi3 board, two LEGO EV3 motors (left on MB, right on MC), ultrasonic distance sensor
(S1).

- **Looking** (`vision.py`): the neural network YOLO11n gets a picture and answers with boxes: "cow, 87 % sure, here".
- **Following** (`driving.py`): it takes the animal that looks tallest, that is the nearest. Is it right of the middle?
  Turn right, the further the harder. Does it fill half of the picture's height? Then we are there: stop.
- **Safety** (`Safety` in `driving.py`) has the last word on every motor command: no driving forward with something nearer
  than 20 cm, with a person close, or when the distance sensor is lost; no driving at all with an empty battery.
- **Broken Wi-Fi:** the dashboard repeats "forward" several times a second while you hold the button. If the rover hears
  nothing for half a second it stops.

Looking and moving run side by side, so a slow picture never delays a stop.

## The disease checker

Every disease has a list of its signs, with how often they are seen: 3 = almost always, 2 = common, 1 = sometimes. Tick
signs, and for each disease we multiply the chances. The result is shown as percent. This is called *naive Bayes*.
"Naive" because it treats the signs as if they had nothing to do with each other.

## Words you may be asked about

| Word | Meaning |
|---|---|
| Server | a program that waits for requests and answers them |
| API | the list of addresses a program answers, such as `/api/animals` |
| JSON | text for data: `{"id": "C001", "heart_rate": 72}` |
| Database, SQLite | tables in one file that can be searched quickly |
| Neural network | a program that learned from many example pictures instead of from rules |
| I2C, SPI | ways for chips to talk over a few wires |
| Thread | a part of a program that runs at the same time as the others |

## Questions people ask

**Why not the cloud?** On a farm the internet is often bad. Here everything works inside one Wi-Fi.

**What if the laptop is off?** The belt keeps about an hour of readings and the barn station a day. If *they* lose power,
the waiting readings are gone.

**Is it safe from strangers?** Devices need the key, people need the password. The traffic is not encrypted (http, not
https), so use your own Wi-Fi and don't put it on the internet like this.

**Did you train the AI yourselves?** No. YOLO11n comes ready-made. It finds animals seen from the side well, and from above
badly.

**How exact are heart rate and oxygen?** The sensor is made for human skin. On an animal hair gets in the way, and the
oxygen formula comes from human fingers. It must be compared with a vet's measurement before anyone relies on it.

**Does skin temperature show fever?** The skin is cooler than the inside of the body, so the limits must be checked on real
animals with a thermometer.

**Does it replace a vet?** No. It says where to look first.

## Try a change yourself

1. `laptop/alerts.py`: change `FEVER = 39.5` to `38.5`, restart the server, start the simulator. How many alerts now?
2. `rover/driving.py`: change `STOP_CM`.
3. `belt/src/screen.h`: change a colour of the display.

After every change run the tests: `python -m pytest tests.py`. Some may fail *because* you changed a limit. That is their
job.
