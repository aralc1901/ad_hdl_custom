# Three generator -> ArrayGen branches, joined by snapshot index.
foreach rtl {beam_input.v beam_sum.v} {
  add_files -norecurse -fileset sources_1 "$ad_hdl_dir/projects/gnss_arraysim/zcu102/$rtl"
}
update_compile_order -fileset sources_1

ad_ip_instance axi_gpio beam_gpio
foreach {key value} {C_IS_DUAL 1 C_GPIO_WIDTH 32 C_GPIO2_WIDTH 32 C_ALL_OUTPUTS 1 C_ALL_INPUTS_2 1} {
  ad_ip_parameter beam_gpio CONFIG.$key $value
}
ad_cpu_interconnect 0x470c0000 beam_gpio
# Existing stream_capture control bits plus route[2], reset[3], mask[6:4], run[7].
foreach {name low high} {reset 3 3 mask 4 6 run 7 7 tone 4 4 gaussian 5 5 prn 6 6} {
  ad_ip_instance xlslice beam_$name [list DIN_WIDTH 32 DIN_FROM $high DIN_TO $low DOUT_WIDTH [expr {$high-$low+1}]]
  ad_connect beam_gpio/gpio_io_o beam_$name/Din
}
ad_ip_instance util_vector_logic beam_reset_not [list C_OPERATION {not} C_SIZE 1]
ad_ip_instance util_vector_logic beam_reset_and [list C_OPERATION {and} C_SIZE 1]
ad_connect beam_reset/Dout beam_reset_not/Op1
ad_connect beam_reset_not/Res beam_reset_and/Op1
ad_connect $sys_cpu_resetn beam_reset_and/Op2

create_bd_cell -type module -reference beam_sum beam_sum_0
ad_connect $sys_cpu_clk beam_sum_0/clk
ad_connect beam_reset_and/Res beam_sum_0/resetn
ad_connect beam_mask/Dout beam_sum_0/enabled

foreach {kind generator port array address} {
  tone jam_tone_0 tone_out fp_arraygen_0 0x47090000
  gaussian jam_gaussian_0 noise_out fp_arraygen_gaussian 0x470a0000
  prn gnss_prn_0 prn_out fp_arraygen_prn 0x470b0000
} {
  create_bd_cell -type ip -vlnv CTTC:array:fp_arraygen_loop:1.0 $array
  ad_connect $sys_cpu_clk $array/ap_clk
  ad_connect beam_reset_and/Res $array/ap_rst_n
  ad_cpu_interconnect $address $array
  ad_ip_instance util_vector_logic beam_${kind}_run [list C_OPERATION {and} C_SIZE 1]
  ad_connect beam_run/Dout beam_${kind}_run/Op1
  ad_connect beam_$kind/Dout beam_${kind}_run/Op2
  ad_connect beam_${kind}_run/Res $array/ap_start
  ad_connect $array/ap_continue VCC
  ad_connect $array/w_realtime_dout GND
  ad_connect $array/w_realtime_empty_n GND

  create_bd_cell -type module -reference beam_input beam_input_$kind
  disconnect_bd_net [get_bd_nets -of_objects [get_bd_pins $generator/${port}_TVALID]] [get_bd_pins ${kind}_capture_0/sample_valid]
  disconnect_bd_net [get_bd_nets -of_objects [get_bd_pins ${kind}_capture_0/sample_ready]] [get_bd_pins $generator/${port}_TREADY]
  ad_connect beam_gpio/gpio_io_o beam_input_$kind/control
  ad_connect beam_$kind/Dout beam_input_$kind/enabled
  ad_connect $generator/${port}_TDATA beam_input_$kind/source_data
  ad_connect $generator/${port}_TVALID beam_input_$kind/source_valid
  ad_connect beam_input_$kind/source_ready $generator/${port}_TREADY
  ad_connect ${kind}_capture_0/sample_ready beam_input_$kind/raw_ready
  ad_connect beam_input_$kind/raw_valid ${kind}_capture_0/sample_valid
  ad_connect beam_input_$kind/fifo_data $array/baseband_in_dout
  ad_connect beam_input_$kind/fifo_available $array/baseband_in_empty_n
  ad_connect $array/baseband_in_read beam_input_$kind/fifo_read
  ad_connect $array/arraygen_out_din beam_sum_0/${kind}_data
  ad_connect $array/arraygen_out_write beam_sum_0/${kind}_write
  ad_connect beam_sum_0/${kind}_space $array/arraygen_out_full_n
}

create_bd_cell -type module -reference stream_capture beam_capture
ad_connect $sys_cpu_clk beam_capture/clk
ad_connect beam_reset_and/Res beam_capture/resetn
ad_connect beam_gpio/gpio_io_o beam_capture/control
ad_connect beam_capture/status beam_gpio/gpio2_io_i
ad_connect beam_sum_0/snapshot_valid beam_capture/sample_valid
ad_connect beam_capture/sample_ready beam_sum_0/snapshot_ready

# Four synchronous 32-bit banks form one 128-bit snapshot. AXI BRAM
# Controller mode forces equal A/B widths, so avoid an asymmetric port.
for {set ant 0} {$ant < 4} {incr ant} {
  set prefix beam_bank$ant
  ad_ip_instance axi_bram_ctrl ${prefix}_axi
  ad_ip_parameter ${prefix}_axi CONFIG.SINGLE_PORT_BRAM 1
  ad_ip_instance blk_mem_gen ${prefix}_bram
  foreach {key value} {Memory_Type True_Dual_Port_RAM Enable_32bit_Address true Write_Width_A 32 Read_Width_A 32 Write_Width_B 32 Read_Width_B 32 Write_Depth_A 1024} {
    ad_ip_parameter ${prefix}_bram CONFIG.$key $value
  }
  ad_connect ${prefix}_axi/BRAM_PORTA ${prefix}_bram/BRAM_PORTA
  ad_connect $sys_cpu_clk ${prefix}_bram/clkb
  ad_connect beam_capture/capture_write_en ${prefix}_bram/enb
  ad_connect beam_capture/capture_write_addr ${prefix}_bram/addrb
  ad_ip_instance xlslice ${prefix}_data [list DIN_WIDTH 128 DIN_FROM [expr {32*$ant+31}] DIN_TO [expr {32*$ant}] DOUT_WIDTH 32]
  ad_connect beam_sum_0/snapshot ${prefix}_data/Din
  ad_connect ${prefix}_data/Dout ${prefix}_bram/dinb
  ad_ip_instance xlconcat ${prefix}_bytes [list NUM_PORTS 4]
  for {set byte 0} {$byte < 4} {incr byte} {
    ad_connect beam_capture/capture_write_en ${prefix}_bytes/In$byte
  }
  ad_connect ${prefix}_bytes/dout ${prefix}_bram/web
  ad_cpu_interconnect [expr {0x470d0000+0x10000*$ant}] ${prefix}_axi
}
