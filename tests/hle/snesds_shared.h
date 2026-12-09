/* Map the packaged instruction records into a host buffer in the test. */
#pragma once
#define SNESDS_STOCK_RAM 1
#define SNESDS_STOCK_PACKED_IR 1
#define SNESDS_STOCK_RESIDENT_IR 1
extern unsigned char test_records[];
#define SNESDS_STOCK_IR_CACHE_ADDR test_records
