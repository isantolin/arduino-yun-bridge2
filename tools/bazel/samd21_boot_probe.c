#include <stdint.h>

extern uint32_t __StackTop;
extern uint32_t __data_load__;
extern uint32_t __data_start__;
extern uint32_t __data_end__;
extern uint32_t __bss_start__;
extern uint32_t __bss_end__;

int main(void);
void Reset_Handler(void);
void Default_Handler(void);

#define SAMD21_WEAK_IRQ(name) \
  void name(void) __attribute__((weak, alias("Default_Handler")))

SAMD21_WEAK_IRQ(NMI_Handler);
SAMD21_WEAK_IRQ(HardFault_Handler);
SAMD21_WEAK_IRQ(SVC_Handler);
SAMD21_WEAK_IRQ(PendSV_Handler);
SAMD21_WEAK_IRQ(SysTick_Handler);
SAMD21_WEAK_IRQ(PM_Handler);
SAMD21_WEAK_IRQ(SYSCTRL_Handler);
SAMD21_WEAK_IRQ(WDT_Handler);
SAMD21_WEAK_IRQ(RTC_Handler);
SAMD21_WEAK_IRQ(EIC_Handler);
SAMD21_WEAK_IRQ(NVMCTRL_Handler);
SAMD21_WEAK_IRQ(DMAC_Handler);
SAMD21_WEAK_IRQ(USB_Handler);
SAMD21_WEAK_IRQ(EVSYS_Handler);
SAMD21_WEAK_IRQ(SERCOM0_Handler);
SAMD21_WEAK_IRQ(SERCOM1_Handler);
SAMD21_WEAK_IRQ(SERCOM2_Handler);
SAMD21_WEAK_IRQ(SERCOM3_Handler);
SAMD21_WEAK_IRQ(SERCOM4_Handler);
SAMD21_WEAK_IRQ(SERCOM5_Handler);
SAMD21_WEAK_IRQ(TCC0_Handler);
SAMD21_WEAK_IRQ(TCC1_Handler);
SAMD21_WEAK_IRQ(TCC2_Handler);
SAMD21_WEAK_IRQ(TC3_Handler);
SAMD21_WEAK_IRQ(TC4_Handler);
SAMD21_WEAK_IRQ(TC5_Handler);
SAMD21_WEAK_IRQ(TC6_Handler);
SAMD21_WEAK_IRQ(TC7_Handler);
SAMD21_WEAK_IRQ(ADC_Handler);
SAMD21_WEAK_IRQ(AC_Handler);
SAMD21_WEAK_IRQ(DAC_Handler);
SAMD21_WEAK_IRQ(PTC_Handler);
SAMD21_WEAK_IRQ(I2S_Handler);

__attribute__((section(".vectors"), used))
const uintptr_t samd21_vectors[44] = {
    (uintptr_t)&__StackTop,
    (uintptr_t)Reset_Handler,
    (uintptr_t)NMI_Handler,
    (uintptr_t)HardFault_Handler,
    0, 0, 0, 0, 0, 0, 0,
    (uintptr_t)SVC_Handler,
    0, 0,
    (uintptr_t)PendSV_Handler,
    (uintptr_t)SysTick_Handler,
    (uintptr_t)PM_Handler,
    (uintptr_t)SYSCTRL_Handler,
    (uintptr_t)WDT_Handler,
    (uintptr_t)RTC_Handler,
    (uintptr_t)EIC_Handler,
    (uintptr_t)NVMCTRL_Handler,
    (uintptr_t)DMAC_Handler,
    (uintptr_t)USB_Handler,
    (uintptr_t)EVSYS_Handler,
    (uintptr_t)SERCOM0_Handler,
    (uintptr_t)SERCOM1_Handler,
    (uintptr_t)SERCOM2_Handler,
    (uintptr_t)SERCOM3_Handler,
    (uintptr_t)SERCOM4_Handler,
    (uintptr_t)SERCOM5_Handler,
    (uintptr_t)TCC0_Handler,
    (uintptr_t)TCC1_Handler,
    (uintptr_t)TCC2_Handler,
    (uintptr_t)TC3_Handler,
    (uintptr_t)TC4_Handler,
    (uintptr_t)TC5_Handler,
    (uintptr_t)TC6_Handler,
    (uintptr_t)TC7_Handler,
    (uintptr_t)ADC_Handler,
    (uintptr_t)AC_Handler,
    (uintptr_t)DAC_Handler,
    (uintptr_t)PTC_Handler,
    (uintptr_t)I2S_Handler,
};

void Default_Handler(void) {
  for (;;) {
    __asm__ volatile("wfi");
  }
}

void Reset_Handler(void) {
  uint32_t* source = &__data_load__;
  for (uint32_t* destination = &__data_start__;
       destination < &__data_end__;) {
    *destination++ = *source++;
  }

  for (uint32_t* destination = &__bss_start__;
       destination < &__bss_end__;) {
    *destination++ = 0;
  }

  (void)main();
  Default_Handler();
}

int main(void) {
  for (;;) {
    __asm__ volatile("wfi");
  }
}
