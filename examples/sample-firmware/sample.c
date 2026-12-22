/*
 * Sample firmware for docs/watch-api.md (variable watch) and docs/fault-api.md (fault report).
 *
 * The tests never run it: they read its ELF (symbols, DWARF types and line table, call frame
 * information). The layout follows the nRF54L15 memory map of the simulated backend: code from
 * 0x00000000, RAM from 0x20000000. After changing this file, run build.py and update the examples.
 */
#include <stdbool.h>
#include <stdint.h>

typedef uint32_t tick_t;

typedef enum {
    MODE_IDLE = 0,
    MODE_MEASURE = 1,
    MODE_SEND = 2,
    MODE_ERROR = 127,
} run_mode_t;

struct sensor {
    int16_t raw;
    float celsius;
    uint8_t channel : 3;
    uint8_t valid : 1;
    uint8_t gain : 4;
    uint16_t history[4];
};

struct app_state {
    volatile tick_t ticks;
    run_mode_t mode;
    struct sensor sensors[2];
    struct sensor *active;
    double average;
    bool enabled;
    union {
        uint32_t word;
        uint8_t bytes[4];
    } flags;
    struct {
        uint16_t sent;
        uint16_t failed;
    } stats;
};

volatile uint32_t g_tick;
volatile float g_temperature = 21.5f;
int16_t g_samples[16];
uint8_t g_matrix[3][4] = {{1, 2, 3, 4}, {5, 6, 7, 8}, {9, 10, 11, 12}};
int64_t g_offset = -42;
double g_ratio = 0.5;
const char g_version[] = "1.4.2";

struct app_state g_state = {
    .mode = MODE_MEASURE,
    .sensors = {
        {.raw = 344, .celsius = 21.5f, .channel = 1, .valid = 1, .gain = 3, .history = {340, 342, 343, 344}},
        {.raw = -80, .celsius = -5.0f, .channel = 2, .valid = 0, .gain = 1, .history = {0, 0, 0, 0}},
    },
    .active = &g_state.sensors[0],
    .average = 21.25,
    .enabled = true,
    .flags = {.word = 0x00000101u},
};

static uint32_t s_errors;

extern uint32_t __stack_top;

/* sdiv: a UsageFault (DIVBYZERO) when CCR.DIV_0_TRP is set and divisor is 0. */
__attribute__((noinline)) static int32_t scale(int32_t value, int32_t divisor)
{
    return value / divisor;
}

/* ldr: a precise BusFault when the address is not mapped. */
__attribute__((noinline)) static uint32_t read_word(uint32_t address)
{
    return *(volatile uint32_t *)address;
}

__attribute__((noinline)) int32_t sensor_update(struct sensor *sensor, int32_t divisor)
{
    static uint32_t calls;

    calls++;
    int32_t value = scale(sensor->raw, divisor);
    sensor->history[calls & 3u] = (uint16_t)value;
    return value;
}

__attribute__((noinline)) void app_step(uint32_t divisor)
{
    static uint32_t calls;

    calls++;
    g_tick++;
    g_state.ticks = g_tick;
    g_samples[g_tick & 15u] = (int16_t)sensor_update(&g_state.sensors[g_tick & 1u], (int32_t)divisor);
    if (g_state.mode == MODE_ERROR) {
        s_errors += read_word(0x60000000u);
    }
}

int main(void)
{
    uint32_t divisor = 4;

    for (;;) {
        app_step(divisor);
        divisor = (divisor + 1u) & 7u;
    }
}

void Reset_Handler(void)
{
    main();
}

/* Each handler spins in place, so LR still holds EXC_RETURN when a debugger halts it. */
void NMI_Handler(void)
{
    for (;;) {
    }
}

void HardFault_Handler(void)
{
    for (;;) {
    }
}

void MemManage_Handler(void)
{
    for (;;) {
    }
}

void BusFault_Handler(void)
{
    for (;;) {
    }
}

void UsageFault_Handler(void)
{
    for (;;) {
    }
}

void SecureFault_Handler(void)
{
    for (;;) {
    }
}

void Default_Handler(void)
{
    for (;;) {
    }
}

__attribute__((section(".vectors"), used)) const uintptr_t vectors[16] = {
    (uintptr_t)&__stack_top,
    (uintptr_t)Reset_Handler,
    (uintptr_t)NMI_Handler,
    (uintptr_t)HardFault_Handler,
    (uintptr_t)MemManage_Handler,
    (uintptr_t)BusFault_Handler,
    (uintptr_t)UsageFault_Handler,
    (uintptr_t)SecureFault_Handler,
    0,
    0,
    0,
    (uintptr_t)Default_Handler,
    (uintptr_t)Default_Handler,
    0,
    (uintptr_t)Default_Handler,
    (uintptr_t)Default_Handler,
};
