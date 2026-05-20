// Diascan firmware — Arduino Uno.
//
// Implements the setup-time sub-protocol documented in
// src/diascan/transport/CLAUDE.md. ASCII, line-terminated by '\n'.
//
// SRAM is tight (2 KB on the Uno) — no String, no float math.
// Fixed-size char buffer for protocol parsing, atol() for ints.
//
// One firmware source, two build envs selected by PlatformIO:
//   * `uno_tmc2208`  → NEMA 17 via TMC2208 (STEP/DIR/EN/MS1/MS2 + optional UART).
//   * `uno_uln2003`  → 28BYJ-48 via ULN2003 (IN1–IN4, half-step).
//
// The host's *Flash firmware* button auto-picks the env from the
// `driver.type` parameter. The wire protocol is identical across both
// builds; commands meaningless to a build reply `ERR not supported`.

#include <Arduino.h>
#include <AccelStepper.h>

#if !defined(DIASCAN_DRIVER_TMC2208) && !defined(DIASCAN_DRIVER_ULN2003)
#  error "Pick exactly one driver: define DIASCAN_DRIVER_TMC2208 or DIASCAN_DRIVER_ULN2003 in platformio.ini build_flags."
#endif
#if defined(DIASCAN_DRIVER_TMC2208) && defined(DIASCAN_DRIVER_ULN2003)
#  error "Both DIASCAN_DRIVER_TMC2208 and DIASCAN_DRIVER_ULN2003 are defined; pick one."
#endif

// =====================================================================
// Pin map + AccelStepper instance — varies by driver
// =====================================================================

#ifdef DIASCAN_DRIVER_TMC2208
#  include <TMCStepper.h>

static constexpr uint8_t PIN_STEP     = 9;
static constexpr uint8_t PIN_DIR      = 8;
static constexpr uint8_t PIN_EN       = 7;   // TMC2208 enable is active LOW
static constexpr uint8_t PIN_MS1      = 5;
static constexpr uint8_t PIN_MS2      = 6;
static constexpr uint8_t PIN_TMC_UART = 4;   // single-wire PDN_UART (via 1kΩ)
static constexpr float   R_SENSE      = 0.11f;  // SilentStepStick

static AccelStepper stepper(AccelStepper::DRIVER, PIN_STEP, PIN_DIR);
static TMC2208Stepper driver(PIN_TMC_UART, PIN_TMC_UART, R_SENSE);
static bool uart_mode  = false;     // when true, microstepping is driven over UART
static bool driver_ok  = false;     // last test_connection() == 0
#endif  // DIASCAN_DRIVER_TMC2208

#ifdef DIASCAN_DRIVER_ULN2003
// 28BYJ-48 wired through a ULN2003 board. AccelStepper's HALF4WIRE
// constructor wants the pins in coil-sequence order; for this driver
// the correct argument order is (IN1, IN3, IN2, IN4) — not the literal
// IN1..IN4 order. Don't change without testing direction on a motor.
static constexpr uint8_t PIN_IN1 = 8;
static constexpr uint8_t PIN_IN2 = 9;
static constexpr uint8_t PIN_IN3 = 10;
static constexpr uint8_t PIN_IN4 = 11;

static AccelStepper stepper(AccelStepper::HALF4WIRE,
                            PIN_IN1, PIN_IN3, PIN_IN2, PIN_IN4);
#endif  // DIASCAN_DRIVER_ULN2003

static constexpr uint8_t PIN_LED  = 13;
static constexpr uint8_t PIN_HALL = 2;   // reserved; unused for now

// =====================================================================
// Shared state + protocol scratch
// =====================================================================

static char buf[48];
static uint8_t buf_len = 0;
static bool buf_overflow = false;   // set on overrun; current line is discarded
static long pending_id = -1;        // id of the in-flight STEP, or -1
static bool dir_reverse = false;    // logical reversal, applied at STEP time

// Lower bounds for the motion params. 0 would deadlock any pending STEP
// because AccelStepper's ramp stalls at 0 speed/accel — clamp instead.
static constexpr long MIN_SPEED = 1;
static constexpr long MIN_ACCEL = 1;

// =====================================================================
// Reply helpers
// =====================================================================

static void reply_ok()                  { Serial.println(F("OK")); }
static void reply_ok_int(long v)        { Serial.print(F("OK ")); Serial.println(v); }
static void reply_err(const __FlashStringHelper* msg) {
  Serial.print(F("ERR ")); Serial.println(msg);
}

// =====================================================================
// TMC2208-specific helpers (compiled out for ULN2003 builds)
// =====================================================================

#ifdef DIASCAN_DRIVER_TMC2208
// TMC2208 MS1/MS2 mapping (pin mode):
//   MS1=L MS2=L → 1/8 (chip default)
//   MS1=H MS2=L → 1/2
//   MS1=L MS2=H → 1/4
//   MS1=H MS2=H → 1/16
static void apply_microstepping_pin(uint8_t mode) {
  uint8_t m1 = LOW, m2 = LOW;
  switch (mode) {
    case 2:  m1 = HIGH; m2 = LOW;  break;
    case 4:  m1 = LOW;  m2 = HIGH; break;
    case 8:  m1 = LOW;  m2 = LOW;  break;
    case 16: m1 = HIGH; m2 = HIGH; break;
    default: return;   // 32/64/128/256 are UART-only
  }
  digitalWrite(PIN_MS1, m1);
  digitalWrite(PIN_MS2, m2);
}

static bool apply_microstepping(uint16_t mode) {
  if (uart_mode) {
    driver.microsteps(mode);
    return true;
  }
  if (mode == 2 || mode == 4 || mode == 8 || mode == 16) {
    apply_microstepping_pin((uint8_t)mode);
    return true;
  }
  return false;
}

static void set_enabled(bool on) {
  digitalWrite(PIN_EN, on ? LOW : HIGH);
  digitalWrite(PIN_LED, on ? HIGH : LOW);
}

static bool enable_uart_mode() {
  driver.begin();
  driver.toff(5);
  driver.rms_current(500);
  driver.microsteps(16);
  driver.en_spreadCycle(false);
  driver.pwm_autoscale(true);
  driver.ihold(16);
  driver_ok = (driver.test_connection() == 0);
  return driver_ok;
}

static void disable_uart_mode() {
  driver_ok = false;
  apply_microstepping_pin(16);
}
#endif  // DIASCAN_DRIVER_TMC2208

#ifdef DIASCAN_DRIVER_ULN2003
// ULN2003 has no driver-enable line, so "EN 0" is interpreted as
// "de-energise the coils". AccelStepper's disableOutputs() drives the
// four IN pins LOW (turning off all four ULN2003 channels — the
// breakout-board LEDs all go out) and switches the pin modes to INPUT
// so further stepper.run() calls are no-ops. enableOutputs() reverses
// it. Without this, AccelStepper leaves whichever coil was last energised
// holding the motor's position with continuous current — wasted heat on
// a gravity-loaded disk that doesn't need a position-hold torque between
// moves. Status LED on D13 mirrors the logical state for visual feedback.
static void set_enabled(bool on) {
  digitalWrite(PIN_LED, on ? HIGH : LOW);
  if (on) {
    stepper.enableOutputs();
  } else {
    stepper.disableOutputs();
  }
}
#endif  // DIASCAN_DRIVER_ULN2003

// =====================================================================
// Protocol parsing
// =====================================================================

static bool starts_with(const char* s, const char* prefix) {
  while (*prefix) {
    if (*s++ != *prefix++) return false;
  }
  return true;
}

static long parse_int_arg(const char* line, uint8_t head_len) {
  return atol(line + head_len);
}

static bool parse_step_args(const char* line, long& delta, long& id) {
  const char* p = line + 5;  // skip "STEP "
  delta = atol(p);
  while (*p && *p != ' ') ++p;
  if (!*p) return false;
  ++p;
  if (!*p) return false;
  id = atol(p);
  return true;
}

static void handle_line(char* line) {
  if (line[0] == 0) return;

  if (starts_with(line, "PING")) {
    Serial.println(F("OK PONG"));
    return;
  }
  if (starts_with(line, "POS?")) {
    long pos = stepper.currentPosition();
    reply_ok_int(dir_reverse ? -pos : pos);
    return;
  }
  if (starts_with(line, "ZERO")) {
    stepper.setCurrentPosition(0);
    reply_ok();
    return;
  }
  if (starts_with(line, "EN ")) {
    set_enabled(parse_int_arg(line, 3) != 0);
    reply_ok();
    return;
  }
  if (starts_with(line, "MS ")) {
#ifdef DIASCAN_DRIVER_TMC2208
    uint16_t mode = (uint16_t)parse_int_arg(line, 3);
    if (apply_microstepping(mode)) reply_ok();
    else reply_err(F("microstep needs UART mode"));
#else
    reply_err(F("not supported (ULN2003)"));
#endif
    return;
  }
  if (starts_with(line, "DIR ")) {
    dir_reverse = parse_int_arg(line, 4) != 0;
    reply_ok();
    return;
  }
  if (starts_with(line, "RT_SPD ")) {
    long v = parse_int_arg(line, 7);
    if (v < MIN_SPEED) v = MIN_SPEED;
    stepper.setMaxSpeed((float)v);
    reply_ok();
    return;
  }
  if (starts_with(line, "RT_ACC ")) {
    long v = parse_int_arg(line, 7);
    if (v < MIN_ACCEL) v = MIN_ACCEL;
    stepper.setAcceleration((float)v);
    reply_ok();
    return;
  }
  if (starts_with(line, "SPD ")) {
    long v = parse_int_arg(line, 4);
    if (v < MIN_SPEED) v = MIN_SPEED;
    stepper.setMaxSpeed((float)v);
    reply_ok();
    return;
  }
  if (starts_with(line, "ACC ")) {
    long v = parse_int_arg(line, 4);
    if (v < MIN_ACCEL) v = MIN_ACCEL;
    stepper.setAcceleration((float)v);
    reply_ok();
    return;
  }
  if (starts_with(line, "UART ")) {
#ifdef DIASCAN_DRIVER_TMC2208
    bool want = parse_int_arg(line, 5) != 0;
    if (want && !uart_mode) {
      uart_mode = true;
      if (enable_uart_mode()) reply_ok();
      else { uart_mode = false; reply_err(F("UART probe failed")); }
    } else if (!want && uart_mode) {
      uart_mode = false;
      disable_uart_mode();
      reply_ok();
    } else {
      reply_ok();
    }
#else
    reply_err(F("not supported (ULN2003)"));
#endif
    return;
  }
  if (starts_with(line, "UART?")) {
#ifdef DIASCAN_DRIVER_TMC2208
    Serial.print(F("OK ")); Serial.println(uart_mode ? (driver_ok ? 1 : 2) : 0);
#else
    Serial.println(F("OK 0"));  // pin/fixed mode, no UART option exists
#endif
    return;
  }
  if (starts_with(line, "CUR ")) {
#ifdef DIASCAN_DRIVER_TMC2208
    if (!uart_mode) { reply_err(F("UART mode off")); return; }
    driver.rms_current((uint16_t)parse_int_arg(line, 4));
    reply_ok();
#else
    reply_err(F("not supported (ULN2003)"));
#endif
    return;
  }
  if (starts_with(line, "IHOLD ")) {
#ifdef DIASCAN_DRIVER_TMC2208
    if (!uart_mode) { reply_err(F("UART mode off")); return; }
    long pct = parse_int_arg(line, 6);
    if (pct < 0) pct = 0; if (pct > 100) pct = 100;
    driver.ihold((uint8_t)((pct * 31L) / 100));
    reply_ok();
#else
    reply_err(F("not supported (ULN2003)"));
#endif
    return;
  }
  if (starts_with(line, "STEALTH ")) {
#ifdef DIASCAN_DRIVER_TMC2208
    if (!uart_mode) { reply_err(F("UART mode off")); return; }
    driver.en_spreadCycle(parse_int_arg(line, 8) == 0);
    reply_ok();
#else
    reply_err(F("not supported (ULN2003)"));
#endif
    return;
  }
  if (starts_with(line, "DRV?")) {
#ifdef DIASCAN_DRIVER_TMC2208
    if (!uart_mode) { reply_err(F("UART mode off")); return; }
    uint32_t s = driver.DRV_STATUS();
    Serial.print(F("OK ")); Serial.println(s, HEX);
#else
    reply_err(F("not supported (ULN2003)"));
#endif
    return;
  }
  if (starts_with(line, "STEP ")) {
    long delta = 0, id = 0;
    if (!parse_step_args(line, delta, id)) {
      reply_err(F("STEP needs <delta> <id>"));
      return;
    }
    if (pending_id >= 0) {
      reply_err(F("STEP already in flight"));
      return;
    }
    if (dir_reverse) delta = -delta;
    pending_id = id;
    stepper.move(delta);
    return;
  }
  if (starts_with(line, "MOVE ")) {
    long target = parse_int_arg(line, 5);
    if (dir_reverse) target = -target;
    pending_id = -1;  // abandon any pending STEP (jog supersedes it)
    stepper.moveTo(target);
    reply_ok();
    return;
  }

  reply_err(F("unknown command"));
}

// =====================================================================
// Setup + loop
// =====================================================================

void setup() {
  pinMode(PIN_LED, OUTPUT);
  pinMode(PIN_HALL, INPUT_PULLUP);

#ifdef DIASCAN_DRIVER_TMC2208
  pinMode(PIN_EN, OUTPUT);
  pinMode(PIN_MS1, OUTPUT);
  pinMode(PIN_MS2, OUTPUT);
  set_enabled(false);
  apply_microstepping_pin(16);
  // Snappy defaults; matches DRIVER_PRESETS["tmc2208"] in db.py so a
  // freshly-flashed Uno without the host doing any tuning still moves
  // briskly.
  stepper.setMaxSpeed(6000.0f);
  stepper.setAcceleration(12000.0f);
#endif

#ifdef DIASCAN_DRIVER_ULN2003
  // AccelStepper sets the four pin modes itself via HALF4WIRE init.
  // 28BYJ-48 in half-step mode tops out around 700 PPS on a no-load
  // gearbox; acceleration above the datasheet PPS is fine because
  // the inertia is tiny once the gearbox is in play.
  set_enabled(false);
  stepper.setMaxSpeed(700.0f);
  stepper.setAcceleration(3000.0f);
#endif

  Serial.begin(115200);
  // Prefix unsolicited boot lines with '#' so the host's reader drops
  // them. Including the driver tag here helps when reading the serial
  // monitor by hand.
#ifdef DIASCAN_DRIVER_TMC2208
  Serial.println(F("# READY tmc2208"));
#else
  Serial.println(F("# READY uln2003"));
#endif
}

void loop() {
  // Drain serial; dispatch on '\n'. Overflowing lines are dropped
  // wholesale and we reply ERR once the terminating '\n' arrives.
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      if (buf_overflow) {
        reply_err(F("line too long"));
        buf_overflow = false;
      } else {
        buf[buf_len] = 0;
        handle_line(buf);
      }
      buf_len = 0;
    } else if (buf_len >= sizeof(buf) - 1) {
      buf_overflow = true;
    } else {
      buf[buf_len++] = c;
    }
  }

  stepper.run();
  if (pending_id >= 0 && stepper.distanceToGo() == 0) {
    Serial.print(F("OK ")); Serial.println(pending_id);
    pending_id = -1;
  }
}
