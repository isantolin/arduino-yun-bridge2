#include <stdint.h>

// ArduinoCore-samd's Reset_Handler calls SystemInit() before main().
uint32_t SystemCoreClock = 1000000UL;

void svcHook(void) {}
void pendSVHook(void) {}
int sysTickHook(void) { return 0; }
void SysTick_DefaultHandler(void) {}

int main(void) {
  for (;;) {
    __asm__ volatile("wfi");
  }
}
