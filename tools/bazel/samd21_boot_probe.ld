/* SAMD21G18A memory map for Arduino Zero with its 8 KiB bootloader. */
ENTRY(Reset_Handler)

MEMORY
{
  FLASH (rx)  : ORIGIN = 0x00002000, LENGTH = 0x0003E000
  RAM   (rwx) : ORIGIN = 0x20000000, LENGTH = 0x00008000
}

__StackTop = ORIGIN(RAM) + LENGTH(RAM);

SECTIONS
{
  .vectors ORIGIN(FLASH) :
  {
    KEEP(*(.vectors))
  } > FLASH

  .text :
  {
    . = ALIGN(4);
    *(.text .text.*)
    *(.rodata .rodata.*)
    . = ALIGN(4);
  } > FLASH

  .data : AT(LOADADDR(.text) + SIZEOF(.text))
  {
    . = ALIGN(4);
    __data_start__ = .;
    *(.data .data.*)
    . = ALIGN(4);
    __data_end__ = .;
  } > RAM

  __data_load__ = LOADADDR(.data);

  .bss (NOLOAD) :
  {
    . = ALIGN(4);
    __bss_start__ = .;
    *(.bss .bss.*)
    *(COMMON)
    . = ALIGN(4);
    __bss_end__ = .;
  } > RAM

  ASSERT(ADDR(.vectors) == ORIGIN(FLASH),
         "SAMD21 vector table must begin at application flash origin")
  ASSERT(__bss_end__ <= __StackTop,
         "SAMD21 static RAM exceeds available SRAM")
}
