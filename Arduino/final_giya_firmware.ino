/*
  GIYA ESP32-S3 firmware - v2 (2026-12-29)

  Same board as the demo Lisa. New in v2 (ported from the demo Lisa firmware):

  1. Power latch on GPIO 36 (was 35 - on this board GPIO 35 is the buzzer).
  2. Temperature: LM35 on GPIO 16. Median of 15 samples every 0.5 s, spikes
     ignored (a real temperature changes slowly), smoothed.
       TEMP:<C>           every 5 s
       TEMP_ALERT:<C>     at/above TEMP_ALERT_C (3 readings in a row) - the
                          buzzer beeps in bursts
       TEMP_OK:<C>        back below TEMP_CLEAR_C - buzzer stops
       TEMP_SENSOR:FAULT  LM35 not reading (unplugged): never alarms
  3. Battery: 3S pack through the divider on GPIO 1, % from the measured
     table (same as the demo Lisa). Measured only with the wheels stopped
     (driving pulls the voltage down).
       BAT:<percent>:<pack volts>   every 5 s
       BAT_LOW:<percent>  once at 20 % - two short beeps, again every 60 s
       BAT_OK:<percent>   back above 25 % (charged)
       BAT_SENSOR:FAULT   no reading (e.g. on USB power at the bench)
  4. Safety shutdown: too hot (>= TEMP_SHUTDOWN_C) or battery < 10 % for
     10 s in a row -> "SHUTDOWN:TEMP:<C>" / "SHUTDOWN:BATTERY:<pct>"; the Pi
     says why and shuts down, the latch cuts power after 25 s. A sensor that
     is not reading never causes a shutdown.
  5. Buzzer on GPIO 35 (active buzzer; set BUZZER_PASSIVE for a passive one).
     One short beep at power-on so you know it works.

  6. OA and AUD are two separate switches, as on the demo Lisa (Pi v1.4.0):
       OA  (HARDWARE:ON/OFF or OA:ON/OFF)  stop before something in front
       AUD (AUD:ON/OFF)                    PERSON_DETECTED for the welcome
     and the app's two sliders: OBST:<cm> (stop distance) and DETECT:<cm>
     (greeting distance). Replies OBST_OK / DETECT_OK / AUD_STATE.
     A greeting fires when someone ARRIVES and re-arms only after the way
     is clear again (and the 10 s cooldown), so a wall is greeted once.

  Unchanged: wheels, elbow servos (GPIO 6 / 7), TF-Luna (I2C 14 / 21),
  obstacle stop + greeting, shutdown button (GPIO 15), UART to the Pi
  (RX 18, TX 17), all commands.
*/

#include <HardwareSerial.h>
#include <Wire.h>
#include <ESP32Servo.h>

// ── MOTOR PINS ─────────────────────────────────────────────
#define RPWM_L  10
#define LPWM_L  9
#define RPWM_R  13
#define LPWM_R  12
#define EN_L    3
#define EN_R    11

#define PWM_FREQ  1000
#define PWM_RES   8

#define MIN_MOVE_PWM 120   // lowest PWM that actually moves the robot — tune this
#define MAX_MOVE_PWM 255

// ── SERVO PINS ─────────────────────────────────────────────
#define SERVO_L_PIN  6
#define SERVO_R_PIN  7

// ── LATCH PIN ──────────────────────────────────────────────
#define LATCH_PIN 36              // v2: same board as the demo Lisa (35 = buzzer)

// ── SHUTDOWN BUTTON ────────────────────────────────────────
#define SHUTDOWN_BTN  15
#define LONG_PRESS_MS 3000
#define LATCH_OFF_MS  15000   // time the Pi gets to shut down before power is cut
#define BTN_DEBOUNCE_MS 30

// ── I2C / TF-LUNA ──────────────────────────────────────────
#define SDA_PIN       14
#define SCL_PIN       21
#define LUNA_ADDR     0x10
#define OBSTACLE_DIST 50          // default; the app's slider sends OBST:<cm>
#define DETECT_DIST   150         // default; the app's slider sends DETECT:<cm>
#define RANGE_MIN_CM  10
#define RANGE_MAX_CM  300
#define COOLDOWN_MS   10000

// ── TEMPERATURE / BUZZER / BATTERY (v2, as the demo Lisa) ──
#define TEMP_PIN        16       // LM35 OUT. Must be GPIO 1-20 on the ESP32-S3
#define BUZZER_PIN      35
#define BUZZER_PASSIVE  false    // false = active buzzer (beeps on HIGH)
#define BUZZER_TONE_HZ  2700     // passive buzzer only
#define TEMP_ALERT_C    55.0f    // alarm at or above this ...
#define TEMP_CLEAR_C    50.0f    // ... until it drops below this
#define TEMP_SENSOR_MIN 1.0f     // below this the LM35 is unplugged, not cold
#define TEMP_SENSOR_MAX 125.0f   // above this it is a wiring fault, not heat
#define TEMP_MAX_STEP_C 8.0f     // a jump bigger than this between readings ...
#define TEMP_JUMP_CONFIRM 4      // ... counts only if 4 readings in a row agree
#define TEMP_READ_MS    500
#define TEMP_REPORT_MS  5000
#define TEMP_SHUTDOWN_C 55.0f    // shut down at or above this (for SAFETY_HOLD_MS)

#define BAT_PIN          1       // ADC_BAT. Must be GPIO 1-20 on the ESP32-S3
#define BAT_DIVIDER      4.286f  // pack volts / pin volts (12.60 / 2.94)
#define BAT_CAL_MV       0       // + if the ESP32 reads lower than your meter
#define BAT_READ_MS      1000
#define BAT_REPORT_MS    5000
#define BAT_IDLE_MS      2000    // wheels stopped this long before measuring
#define BAT_LOW_PCT      20
#define BAT_LOW_CLEAR    25
#define BAT_LOW_BEEP_MS  60000   // low battery: two short beeps this often
#define BAT_SHUTDOWN_PCT 10      // shut down below this (for SAFETY_HOLD_MS)
#define BAT_SENSOR_MIN_MV 1000   // pin below this = no battery reading, not empty
#define SAFETY_HOLD_MS   10000   // condition must last this long (no false alarms)
#define SAFETY_LATCH_OFF_MS 25000 // Pi says why + shuts down before power is cut
// Measured (demo Lisa): voltage at the ESP32 pin for 0,10,20 ... 100 %
const int BAT_TABLE_MV[11] = {2260, 2330, 2400, 2450, 2520, 2590,
                              2660, 2730, 2800, 2870, 2940};

HardwareSerial PiSerial(2);
Servo servoL;
Servo servoR;

// ── SERVO LIMITS ───────────────────────────────────────────
const int L_MIN    = 90;
const int L_MAX    = 180;
const int L_CENTER = 90;
const int R_MIN    = 90;
const int R_MAX    = 0;
const int R_CENTER = 90;

// ── STATE ──────────────────────────────────────────────────
int           motorSpeed       = 255;
int           servoSpeed       = 100;
int           currentPosL      = 90;
int           currentPosR      = 90;
int           targetPosL       = 90;
int           targetPosR       = 90;
int           lunaDistance     = 999;
bool          obstacleAhead    = false;
char          currentDir[12]   = "stop";
char          savedDir[12]     = "stop";
unsigned long lastGreeted      = 0;
unsigned long lastLuna         = 0;
unsigned long lastServoUpdate  = 0;
unsigned long lastCmdTime      = 0;
bool          robotMoving      = false;
bool          hardwareEnabled  = true;   // OA: stop before obstacles
bool          audEnabled       = true;   // AUD: greet a person who comes close
int           obstacleDist     = OBSTACLE_DIST;
int           detectDist       = DETECT_DIST;
bool          greetArmed       = true;   // re-armed once the way is clear
bool          shutdownTriggered = false;
unsigned long latchOffAt        = 0;   // when power is cut
unsigned long lastCountMsg      = 0;

// ── TEMPERATURE / BATTERY / BUZZER STATE (v2) ──────────────
float         tempC            = NAN;   // smoothed, NAN until the first read
bool          tempAlert        = false;
bool          tempFault        = false;
int           tempHotCount     = 0;
int           tempJumpCount    = 0;
unsigned long lastTempRead     = 0;
unsigned long lastTempReport   = 0;
unsigned long buzzStepAt       = 0;
int           buzzStep         = 0;
bool          buzzerOn         = false;
unsigned long beepUntil        = 0;     // short beeps (power-on, low battery)
int           beepsLeft        = 0;
float         batMv            = NAN;   // smoothed pin voltage, NAN until read
int           batPct           = -1;    // -1 until the first reading
bool          batLow           = false;
bool          batFault         = false;
unsigned long lastBatRead      = 0;
unsigned long lastBatReport    = 0;
unsigned long lastLowBeep      = 0;
unsigned long motorsStoppedAt  = 0;
void buzzer(bool on);
void startShutdown(bool fromButton, const char* reason = NULL);

// ── BUTTON STATE ───────────────────────────────────────────
unsigned long btnPressStart = 0;
bool          btnWasPressed = false;
bool          btnReleasedOnce = false; // ignore the press that switched us ON
bool          btnRaw        = false;
unsigned long btnRawSince   = 0;

// ── SPEED MAPPING ──────────────────────────────────────────
// Convert app speed (0–200) to a usable PWM, with a deadband floor.
// app 0 -> 0 (stopped), app 1..200 -> MIN_MOVE_PWM..MAX_MOVE_PWM
int appSpeedToPWM(int appVal) {
  appVal = constrain(appVal, 0, 200);
  if (appVal == 0) return 0;
  return map(appVal, 1, 200, MIN_MOVE_PWM, MAX_MOVE_PWM);
}

// ── MOTOR HELPERS ──────────────────────────────────────────
void setMotor(int pinFwd, int pinBwd, int speed, bool forward) {
  if (forward) {
    ledcWrite(pinFwd, speed);
    ledcWrite(pinBwd, 0);
  } else {
    ledcWrite(pinFwd, 0);
    ledcWrite(pinBwd, speed);
  }
}

// ── STOP MOTORS ────────────────────────────────────────────
void stopMotors() {
  digitalWrite(EN_L, LOW);
  digitalWrite(EN_R, LOW);
  ledcWrite(RPWM_L, 0);
  ledcWrite(LPWM_L, 0);
  ledcWrite(RPWM_R, 0);
  ledcWrite(LPWM_R, 0);
  strcpy(currentDir, "stop");
  if (robotMoving) motorsStoppedAt = millis();     // battery: wait for it to settle
  robotMoving = false;
  Serial.println("[MOTOR] STOP");
}

// ── EXECUTE MOVE ───────────────────────────────────────────
void executeMove(const char* dir) {
  strncpy(currentDir, dir, 11);
  currentDir[11] = '\0';

  if (strcmp(dir, "stop") != 0) {
    strncpy(savedDir, dir, 11);
    savedDir[11] = '\0';
    robotMoving = true;
  } else {
    robotMoving = false;
  }

  if (strcmp(dir, "forward") == 0 && obstacleAhead && hardwareEnabled) {
    stopMotors();
    strcpy(savedDir, "stop");
    PiSerial.print("BLOCKED:");
    PiSerial.println(lunaDistance);
    Serial.println("[MOTOR] BLOCKED - OBSTACLE");
    return;
  }

  if (strcmp(dir, "stop") == 0) {
    stopMotors();
    return;
  }

  digitalWrite(EN_L, HIGH);
  digitalWrite(EN_R, HIGH);

  if (strcmp(dir, "forward") == 0) {
    setMotor(RPWM_L, LPWM_L, motorSpeed, true);
    setMotor(RPWM_R, LPWM_R, motorSpeed, true);
    Serial.println("[MOTOR] FORWARD");
  }
  else if (strcmp(dir, "backward") == 0) {
    setMotor(RPWM_L, LPWM_L, motorSpeed, false);
    setMotor(RPWM_R, LPWM_R, motorSpeed, false);
    Serial.println("[MOTOR] BACKWARD");
  }
  else if (strcmp(dir, "left") == 0) {
    setMotor(RPWM_L, LPWM_L, motorSpeed, false);
    setMotor(RPWM_R, LPWM_R, motorSpeed, true);
    Serial.println("[MOTOR] LEFT");
  }
  else if (strcmp(dir, "right") == 0) {
    setMotor(RPWM_L, LPWM_L, motorSpeed, true);
    setMotor(RPWM_R, LPWM_R, motorSpeed, false);
    Serial.println("[MOTOR] RIGHT");
  }
}

// ── SERVO UPDATE ───────────────────────────────────────────
void updateServos() {
  unsigned long now      = millis();
  unsigned long interval = (unsigned long)map(servoSpeed, 0, 100, 50, 5);
  if (now - lastServoUpdate < interval) return;
  lastServoUpdate = now;

  int step = map(servoSpeed, 0, 100, 1, 8);

  if (currentPosL < targetPosL) {
    currentPosL = min(currentPosL + step, targetPosL);
    servoL.write(currentPosL);
  } else if (currentPosL > targetPosL) {
    currentPosL = max(currentPosL - step, targetPosL);
    servoL.write(currentPosL);
  }

  if (currentPosR < targetPosR) {
    currentPosR = min(currentPosR + step, targetPosR);
    servoR.write(currentPosR);
  } else if (currentPosR > targetPosR) {
    currentPosR = max(currentPosR - step, targetPosR);
    servoR.write(currentPosR);
  }
}

// ── MOVE SERVOS ────────────────────────────────────────────
void moveServos(int value, const char* hand) {
  value = constrain(value, 0, 2000);

  if (strcmp(hand, "left") == 0) {
    targetPosL = map(value, 0, 2000, L_MIN, L_MAX);
    Serial.print("[SERVO] LEFT -> "); Serial.println(targetPosL);
  }
  else if (strcmp(hand, "right") == 0) {
    targetPosR = map(value, 0, 2000, R_MIN, R_MAX);
    Serial.print("[SERVO] RIGHT -> "); Serial.println(targetPosR);
  }
  else if (strcmp(hand, "both") == 0) {
    targetPosL = map(value, 0, 2000, L_MIN, L_MAX);
    targetPosR = map(value, 0, 2000, R_MIN, R_MAX);
    Serial.print("[SERVO] BOTH L="); Serial.print(targetPosL);
    Serial.print(" R="); Serial.println(targetPosR);
  }
}

// ── HOME SERVOS ────────────────────────────────────────────
void homeServos() {
  targetPosL  = L_CENTER;
  targetPosR  = R_CENTER;
  currentPosL = L_CENTER;
  currentPosR = R_CENTER;
  servoL.write(L_CENTER);
  servoR.write(R_CENTER);
  Serial.println("[SERVO] HOMED");
}

// ── TF-LUNA ────────────────────────────────────────────────
void readLuna() {
  if (!hardwareEnabled && !audEnabled) return;   // both off: sensor idle
  if (millis() - lastLuna < 100) return;
  lastLuna = millis();

  Wire.beginTransmission(LUNA_ADDR);
  Wire.write(0x00);
  if (Wire.endTransmission(false) != 0) {
    Serial.println("[LUNA] TX ERROR");
    return;
  }

  Wire.requestFrom((uint8_t)LUNA_ADDR, (uint8_t)2);
  if (Wire.available() < 2) {
    Serial.println("[LUNA] NO DATA");
    return;
  }

  int low  = Wire.read();
  int high = Wire.read();
  int dist = low | (high << 8);

  if (dist <= 0 || dist > 800) return;

  lunaDistance  = dist;
  obstacleAhead = hardwareEnabled && (dist < obstacleDist);

  if (obstacleAhead && strcmp(currentDir, "forward") == 0) {
    stopMotors();
    strcpy(savedDir, "stop");
    PiSerial.print("BLOCKED:");
    PiSerial.println(dist);
    Serial.print("[LUNA] AUTO STOP: ");
    Serial.println(dist);
  }

  if (dist > detectDist + 20) greetArmed = true;    // the way is clear again
  if (audEnabled && greetArmed
      && dist < detectDist
      && !robotMoving
      && strcmp(currentDir, "stop") == 0
      && millis() - lastGreeted > COOLDOWN_MS) {
    lastGreeted = millis();
    greetArmed = false;
    PiSerial.print("PERSON_DETECTED:");
    PiSerial.println(dist);
    Serial.print("[LUNA] PERSON DETECTED: ");
    Serial.println(dist);
  }
}

// ── LATCH SHUTDOWN (button or Pi) ─────────────────────────
// NON-BLOCKING. The old version sat in delay() for 15 s: no serial, no
// servo updates, no replies to the Pi. Now the countdown runs from loop()
// and everything else keeps working while it does.
//
// fromButton: the button started it, so the Pi must be told to shut down.
// From LATCH:OFF the Pi is already shutting down.
void startShutdown(bool fromButton, const char* reason) {
  if (shutdownTriggered) {
    // Already counting down (e.g. button pressed, then the Pi's own
    // LATCH:OFF arrives). Confirm again so the Pi stops retrying.
    PiSerial.println("LATCH:COUNTDOWN");
    return;
  }
  shutdownTriggered = true;
  unsigned long offMs = reason ? SAFETY_LATCH_OFF_MS : LATCH_OFF_MS;
  latchOffAt   = millis() + offMs;
  lastCountMsg = 0;

  stopMotors();
  strcpy(savedDir, "stop");
  homeServos();

  if (reason) {
    PiSerial.print("SHUTDOWN:"); PiSerial.println(reason);
    Serial.print("[SAFETY] shutdown: "); Serial.println(reason);
  } else if (fromButton) {
    PiSerial.println("SHUTDOWN");
    Serial.println("[LATCH] Button held 3s - SHUTDOWN sent to Pi");
  } else {
    Serial.println("[LATCH] Pi/app shutdown");
  }
  PiSerial.println("LATCH:COUNTDOWN");
  Serial.print("[LATCH] power cut in ");
  Serial.print(offMs / 1000);
  Serial.println("s");
}

void pollLatch() {
  if (!shutdownTriggered) return;
  unsigned long now = millis();
  if ((long)(now - latchOffAt) >= 0) {
    Serial.println("[LATCH] OFF - cutting power now");
    buzzer(false);
    stopMotors();
    servoL.detach();
    servoR.detach();
    digitalWrite(LATCH_PIN, LOW);
    // If we are still running (USB power on the bench), stay here instead
    // of carrying on as a robot that thinks it has shut down.
    while (true) delay(1000);
  }
  if (now - lastCountMsg >= 1000) {
    lastCountMsg = now;
    Serial.print("[LATCH] Power cut in ");
    Serial.print((latchOffAt - now + 999) / 1000);
    Serial.println("s...");
  }
}

// ── BUTTON CHECK ───────────────────────────────────────────
// Debounced, and ignored until it has been released once after boot: if the
// same button switches the robot ON, holding it a little long at power-up
// must not count as a 3-second shutdown press.
void checkButton() {
  if (shutdownTriggered) return;

  bool raw = (digitalRead(SHUTDOWN_BTN) == HIGH);   // pressed = LOW
  unsigned long now = millis();
  if (raw != btnRaw) { btnRaw = raw; btnRawSince = now; }
  if (now - btnRawSince < BTN_DEBOUNCE_MS) return;  // still bouncing
  bool pressed = btnRaw;

  if (!btnReleasedOnce) {
    if (!pressed) btnReleasedOnce = true;
    return;
  }

  if (pressed && !btnWasPressed) {
    btnPressStart = now;
    btnWasPressed = true;
    Serial.println("[BTN] Pressed...");
  }
  else if (!pressed && btnWasPressed) {
    btnWasPressed = false;
    Serial.println("[BTN] Released - short press ignored");
  }
  else if (pressed && btnWasPressed && now - btnPressStart >= LONG_PRESS_MS) {
    Serial.println("[BTN] Long press 3s - initiating shutdown!");
    startShutdown(true);
  }
}

// ── BUZZER (v2) ────────────────────────────────────────────
void buzzer(bool on) {
  if (on == buzzerOn) return;
  buzzerOn = on;
  if (BUZZER_PASSIVE) ledcWriteTone(BUZZER_PIN, on ? BUZZER_TONE_HZ : 0);
  else                digitalWrite(BUZZER_PIN, on ? HIGH : LOW);
}

void shortBeeps(int n) { beepsLeft = n * 2; beepUntil = 0; }

// Non-blocking. While hot: three 200 ms beeps, 1.5 s pause (alarm wins).
// Otherwise any short beeps that were asked for (power-on, low battery).
void updateBuzzer() {
  unsigned long now = millis();
  if (shutdownTriggered) { buzzer(false); buzzStep = 0; beepsLeft = 0; return; }
  if (tempAlert) {
    static const unsigned int pattern[] = {200, 200, 200, 200, 200, 1500};
    if (now < buzzStepAt) return;
    buzzer(buzzStep % 2 == 0 && buzzStep < 5);     // steps 0,2,4 = beep
    buzzStepAt = now + pattern[buzzStep];
    buzzStep = (buzzStep + 1) % 6;
    return;
  }
  buzzStep = 0;
  if (beepsLeft > 0) {
    if (now < beepUntil) return;
    buzzer(beepsLeft % 2 == 0);                    // on, off, on, off ...
    beepUntil = now + 150;
    beepsLeft--;
    return;
  }
  buzzer(false);
}

// ── TEMPERATURE (LM35: 10 mV per degree C) (v2) ────────────
void readTemperature() {
  unsigned long now = millis();
  if (now - lastTempRead < TEMP_READ_MS) return;
  lastTempRead = now;

  // Median of 15 samples: motor / servo noise on the ADC cannot move it.
  uint16_t v[15];
  for (int i = 0; i < 15; i++) { v[i] = analogReadMilliVolts(TEMP_PIN); delayMicroseconds(200); }
  for (int i = 1; i < 15; i++) {
    uint16_t x = v[i]; int j = i - 1;
    while (j >= 0 && v[j] > x) { v[j + 1] = v[j]; j--; }
    v[j + 1] = x;
  }
  float c = v[7] / 10.0f;

  if (c < TEMP_SENSOR_MIN || c > TEMP_SENSOR_MAX) {   // unplugged / broken wire
    if (!tempFault) {
      tempFault = true;
      Serial.printf("[TEMP] sensor not reading right (%u mV) - check the LM35 wiring\n", v[7]);
      PiSerial.println("TEMP_SENSOR:FAULT");
    }
    tempHotCount = 0;
    if (tempAlert) { tempAlert = false; PiSerial.println("TEMP_OK:0.0"); }
    tempC = NAN;
    return;                                   // never alarm on a dead sensor
  }
  if (tempFault) { tempFault = false; PiSerial.println("TEMP_SENSOR:OK"); }
  bool jumped = false;
  if (!isnan(tempC) && fabsf(c - tempC) > TEMP_MAX_STEP_C) {
    if (++tempJumpCount < TEMP_JUMP_CONFIRM) return;  // a spike, not heat
    jumped = true;                            // it stayed there: it is real
  }
  tempJumpCount = 0;
  tempC = (isnan(tempC) || jumped) ? c : tempC * 0.7f + c * 0.3f;

  if (!tempAlert) {
    tempHotCount = (tempC >= TEMP_ALERT_C) ? tempHotCount + 1 : 0;
    if (tempHotCount >= 3) {                  // 1.5 s above the limit
      tempAlert = true;
      buzzStep = 0; buzzStepAt = 0;
      Serial.print("[TEMP] HIGH TEMPERATURE: "); Serial.println(tempC, 1);
      PiSerial.print("TEMP_ALERT:"); PiSerial.println(tempC, 1);
    }
  } else if (tempC < TEMP_CLEAR_C) {
    tempAlert = false;
    tempHotCount = 0;
    Serial.print("[TEMP] back to normal: "); Serial.println(tempC, 1);
    PiSerial.print("TEMP_OK:"); PiSerial.println(tempC, 1);
  }

  if (now - lastTempReport >= TEMP_REPORT_MS) {
    lastTempReport = now;
    PiSerial.print("TEMP:"); PiSerial.println(tempC, 1);
  }
}

// ── BATTERY (v2) ───────────────────────────────────────────
int batPercentFromMv(float mv) {
  if (mv <= BAT_TABLE_MV[0])  return 0;
  if (mv >= BAT_TABLE_MV[10]) return 100;
  for (int i = 0; i < 10; i++) {
    if (mv < BAT_TABLE_MV[i + 1]) {
      float f = (mv - BAT_TABLE_MV[i]) / (float)(BAT_TABLE_MV[i + 1] - BAT_TABLE_MV[i]);
      return (int)(i * 10 + f * 10 + 0.5f);
    }
  }
  return 100;
}

void readBattery() {
  unsigned long now = millis();
  if (now - lastBatRead < BAT_READ_MS) return;
  lastBatRead = now;
  if (now < 3000) return;                     // power-on: let the reading settle

  bool idle = !robotMoving && now - motorsStoppedAt >= BAT_IDLE_MS;
  if (idle || isnan(batMv)) {                 // first reading always
    uint32_t mv = 0;
    for (int i = 0; i < 16; i++) mv += analogReadMilliVolts(BAT_PIN);
    float m = mv / 16.0f + BAT_CAL_MV;
    if (m < BAT_SENSOR_MIN_MV) {
      if (!batFault) {
        batFault = true;
        Serial.println("[BAT] no reading on BAT_PIN - check the divider");
        PiSerial.println("BAT_SENSOR:FAULT");
      }
      return;
    }
    if (batFault) { batFault = false; PiSerial.println("BAT_SENSOR:OK"); }
    batMv = isnan(batMv) ? m : batMv * 0.8f + m * 0.2f;

    int p = batPercentFromMv(batMv);
    if (batPct < 0 || abs(p - batPct) >= 2 || p == 0 || p == 100) batPct = p;

    if (!batLow && batPct <= BAT_LOW_PCT) {
      batLow = true;
      lastLowBeep = 0;                        // beep now
      Serial.print("[BAT] LOW: "); Serial.print(batPct); Serial.println("%");
      PiSerial.print("BAT_LOW:"); PiSerial.println(batPct);
    } else if (batLow && batPct >= BAT_LOW_CLEAR) {
      batLow = false;
      PiSerial.print("BAT_OK:"); PiSerial.println(batPct);
    }
  }
  if (batLow && !batFault && (lastLowBeep == 0 || now - lastLowBeep >= BAT_LOW_BEEP_MS)) {
    lastLowBeep = now;
    shortBeeps(2);
  }

  if (batPct >= 0 && (lastBatReport == 0 || now - lastBatReport >= BAT_REPORT_MS)) {
    lastBatReport = now;
    PiSerial.print("BAT:"); PiSerial.print(batPct);
    PiSerial.print(":"); PiSerial.println(batMv * BAT_DIVIDER / 1000.0f, 2);
  }
}

// ── SAFETY SHUTDOWN (v2) ───────────────────────────────────
void checkSafety() {
  static unsigned long hotSince = 0, lowSince = 0;
  if (shutdownTriggered) return;
  unsigned long now = millis();
  char reason[24];

  bool hot = !tempFault && !isnan(tempC) && tempC >= TEMP_SHUTDOWN_C;
  if (!hot) hotSince = 0;
  else if (hotSince == 0) hotSince = now;
  else if (now - hotSince >= SAFETY_HOLD_MS) {
    snprintf(reason, sizeof(reason), "TEMP:%.1f", tempC);
    hotSince = lowSince = 0;
    startShutdown(false, reason);
    return;
  }

  bool low = !batFault && batPct >= 0 && batPct < BAT_SHUTDOWN_PCT;
  if (!low) lowSince = 0;
  else if (lowSince == 0) lowSince = now;
  else if (now - lowSince >= SAFETY_HOLD_MS) {
    snprintf(reason, sizeof(reason), "BATTERY:%d", batPct);
    hotSince = lowSince = 0;
    startShutdown(false, reason);
  }
}

// ── SERIAL HANDLER ─────────────────────────────────────────
void handleCommand(char* buf);

// Non-blocking line reader. The old one waited up to 30 ms for a line and
// then THREW AWAY everything else in the buffer - so a LATCH:OFF arriving
// right behind another command was silently lost.
void handleSerial() {
  static char line[64];
  static int  len = 0;
  while (PiSerial.available()) {
    char c = PiSerial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      line[len] = '\0';
      if (len > 0) handleCommand(line);
      len = 0;
    } else if (len < 63) {
      line[len++] = c;
    } else {
      len = 0;                      // garbage line, drop it
    }
  }
}

void handleCommand(char* buf) {
  Serial.print("[CMD] "); Serial.println(buf);

  // While the countdown runs, nothing may move the robot.
  if (shutdownTriggered &&
      (strncmp(buf, "MOVE:", 5) == 0 || strncmp(buf, "POS:", 4) == 0 ||
       strcmp(buf, "RESUME") == 0)) {
    Serial.println("[LATCH] shutting down - command ignored");
    return;
  }

  if (strncmp(buf, "MOVE:", 5) == 0) {
    lastCmdTime = millis();
    executeMove(buf + 5);
  }
  else if (strncmp(buf, "SPEED:", 6) == 0) {
    // App sends 0-200
    motorSpeed = appSpeedToPWM(atoi(buf+6));
    Serial.print("[MOTOR SPEED] "); Serial.println(motorSpeed);
    if (robotMoving) executeMove(currentDir);
  }
  else if (strncmp(buf, "TOPSPEED:", 9) == 0) {
    servoSpeed = constrain(atoi(buf+9), 0, 100);
    Serial.print("[SERVO SPEED] "); Serial.println(servoSpeed);
  }
  else if (strcmp(buf, "HOME") == 0 ||
           strcmp(buf, "HOME:left") == 0 ||
           strcmp(buf, "HOME:right") == 0) {
    homeServos();
  }
  else if (strcmp(buf, "RESUME") == 0) {
    executeMove(savedDir);
    PiSerial.println("Resumed");
    Serial.print("[RESUME] "); Serial.println(savedDir);
  }
  else if (strncmp(buf, "POS:", 4) == 0) {
    char* p1 = strchr(buf+4, ':');
    if (!p1) return;
    char* p2 = strchr(p1+1, ':');
    if (!p2) return;
    *p1 = '\0'; *p2 = '\0';
    const char* part = buf+4;
    int         val  = atoi(p1+1);
    const char* hand = p2+1;
    if (strcmp(part, "elbow") == 0) {
      moveServos(val, hand);
    } else {
      Serial.print("[IGNORE] "); Serial.println(part);
    }
  }
  else if (strncmp(buf, "OBST:", 5) == 0) {
    obstacleDist = constrain(atoi(buf + 5), RANGE_MIN_CM, RANGE_MAX_CM);
    PiSerial.print("OBST_OK:"); PiSerial.println(obstacleDist);
  }
  else if (strncmp(buf, "DETECT:", 7) == 0) {
    detectDist = constrain(atoi(buf + 7), RANGE_MIN_CM, RANGE_MAX_CM);
    PiSerial.print("DETECT_OK:"); PiSerial.println(detectDist);
  }
  else if (strcmp(buf, "AUD:ON") == 0 || strcmp(buf, "AUD:OFF") == 0) {
    audEnabled = (strcmp(buf, "AUD:ON") == 0);
    greetArmed = true;
    PiSerial.println(audEnabled ? "AUD_STATE:ON" : "AUD_STATE:OFF");
  }
  else if (strcmp(buf, "OA:ON") == 0 || strcmp(buf, "OA:OFF") == 0) {
    hardwareEnabled = (strcmp(buf, "OA:ON") == 0);
    obstacleAhead   = false;
    PiSerial.println(hardwareEnabled ? "HW:ON" : "HW:OFF");
  }
  else if (strcmp(buf, "HARDWARE:ON") == 0) {
    hardwareEnabled = true;
    obstacleAhead   = false;
    Serial.println("[HW] Enabled");
    PiSerial.println("HW:ON");
  }
  else if (strcmp(buf, "HARDWARE:OFF") == 0) {
    hardwareEnabled = false;
    obstacleAhead   = false;
    Serial.println("[HW] Disabled");
    PiSerial.println("HW:OFF");
  }
  // ── LATCH OFF — app/Pi initiated shutdown ──────────────
  else if (strcmp(buf, "LATCH:OFF") == 0) {
    startShutdown(false);
  }
}

// ── SETUP ──────────────────────────────────────────────────
void setup() {
  // FIRST: hold the power on. Anything before this line runs on the
  // momentary press alone and the robot would switch off when it is released.
  pinMode(LATCH_PIN, OUTPUT);
  digitalWrite(LATCH_PIN, HIGH);
  pinMode(SHUTDOWN_BTN, INPUT_PULLDOWN);     // button to GND, pressed = LOW
                                           // (plus 10k to 3.3V on the board)
  Serial.begin(115200);
  PiSerial.begin(115200, SERIAL_8N1, 18, 17);
  Serial.println("[LATCH] ON - power held (GPIO 36)");

  // v2: buzzer, LM35, battery
  if (BUZZER_PASSIVE) ledcAttach(BUZZER_PIN, BUZZER_TONE_HZ, 8);
  else { pinMode(BUZZER_PIN, OUTPUT); digitalWrite(BUZZER_PIN, LOW); }
  analogSetPinAttenuation(TEMP_PIN, ADC_11db);   // full 0-3.1 V range
  analogSetPinAttenuation(BAT_PIN,  ADC_11db);   // battery: 2.26-2.94 V at the pin
  Serial.printf("[TEMP] LM35 on GPIO %d, alarm at %.0f C\n", TEMP_PIN, TEMP_ALERT_C);
  Serial.printf("[BAT] divider on GPIO %d, low at %d %%\n", BAT_PIN, BAT_LOW_PCT);
  Serial.println("[BTN] Shutdown button ready");

  delay(100);
  while (PiSerial.available()) PiSerial.read();
  Serial.println("[SERIAL] Buffer cleared");

  Wire.begin(SDA_PIN, SCL_PIN);
  Wire.setClock(100000);
  Serial.println("[LUNA] I2C started");

  ESP32PWM::allocateTimer(0);
  ESP32PWM::allocateTimer(1);
  ESP32PWM::allocateTimer(2);
  ESP32PWM::allocateTimer(3);

  servoL.setPeriodHertz(50);
  servoR.setPeriodHertz(50);
  servoL.attach(SERVO_L_PIN, 500, 2400);
  servoR.attach(SERVO_R_PIN, 500, 2400);

  ledcAttach(RPWM_L, PWM_FREQ, PWM_RES);
  ledcAttach(LPWM_L, PWM_FREQ, PWM_RES);
  ledcAttach(RPWM_R, PWM_FREQ, PWM_RES);
  ledcAttach(LPWM_R, PWM_FREQ, PWM_RES);

  ledcWrite(RPWM_L, 0); ledcWrite(LPWM_L, 0);
  ledcWrite(RPWM_R, 0); ledcWrite(LPWM_R, 0);

  pinMode(EN_L, OUTPUT); digitalWrite(EN_L, LOW);
  pinMode(EN_R, OUTPUT); digitalWrite(EN_R, LOW);

  lastCmdTime = millis();

  // Default motor speed = app value 100 (until the app sends SPEED:)
  motorSpeed = appSpeedToPWM(100);
  Serial.print("[MOTOR] default speed PWM "); Serial.println(motorSpeed);

  delay(200);
  homeServos();

  shortBeeps(1);                              // v2: the buzzer works
  Serial.println("[SYSTEM] Giya ready");
  PiSerial.println("Giya ready.");
}

// ── LOOP ───────────────────────────────────────────────────
void loop() {
  checkButton();
  pollLatch();
  if (!shutdownTriggered) readLuna();   // no greetings while going down
  handleSerial();
  updateServos();
  readTemperature();                          // v2
  readBattery();
  checkSafety();
  updateBuzzer();

  // Watchdog
  if (millis() - lastCmdTime > 500 && robotMoving) {
    Serial.println("[WATCHDOG] No command — stopping motors");
    stopMotors();
  }

  static unsigned long lastPrint = 0;
  if (millis() - lastPrint > 2000) {
    lastPrint = millis();
    Serial.print("Dist:"); Serial.print(lunaDistance);
    Serial.print(" Obs:"); Serial.print(obstacleAhead);
    Serial.print(" HW:"); Serial.print(hardwareEnabled);
    Serial.print(" Dir:"); Serial.print(currentDir);
    Serial.print(" Temp:"); Serial.print(tempC, 1);
    Serial.print(tempAlert ? "C(ALERT)" : "C");
    Serial.print(" Bat:"); Serial.print(batPct);
    Serial.print("% pack="); Serial.print(batMv * BAT_DIVIDER / 1000.0f, 2);
    Serial.print(" Btn:"); Serial.println(digitalRead(SHUTDOWN_BTN));
  }
}
