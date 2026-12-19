#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
File: tide.py
Author: K. Howell
Version: 1.0
Date: 2025-03-29
Description:
Acquire, process and display the data obtained from various sensors and
weather reports. Combine current observations with atmospheric and marine
forecasts for local display and website presentation.
"""
import sys
import os
import subprocess
from datetime import datetime, timedelta
import time
import logging
import logging.handlers
import gzip
import shutil
import tidehelper
import tideget
import tidedatabase
import tidepredict
import tideprocess
import tidealerts
import tidehtml
import tidewxhtml
import tidesensors
import tidecloud
from tidenote import NotehubReceiver
#
# Setup Logging to console and file
#
logger = logging.getLogger(__name__)
level = logging.WARNING
if 'debug' in sys.argv:
    level = logging.DEBUG
elif 'log' in sys.argv:
    level = logging.INFO

MAX_ROTATED_LOGS = 7

def _cascade_rotate(source, dest):
  """Apache-style rotation: the most recently rotated log (newtide.log.1)
  stays plain, uncompressed text for one full day, matching
  /var/log/apache2/error.log.1's own convention, so it can be read
  directly without unzipping. It's only compressed once a newer
  rotation bumps it down to newtide.log.2.gz. Anything beyond
  MAX_ROTATED_LOGS is deleted. The 'dest' argument from
  TimedRotatingFileHandler's own naming is unused -- rotated files are
  named and numbered entirely by this function instead.
  """
  base = 'newtide.log'
  oldest = f'{base}.{MAX_ROTATED_LOGS}.gz'
  if os.path.exists(oldest):
    os.remove(oldest)
  for n in range(MAX_ROTATED_LOGS - 1, 1, -1):
    older = f'{base}.{n}.gz'
    newer = f'{base}.{n + 1}.gz'
    if os.path.exists(older):
      os.rename(older, newer)
  previous_plain = f'{base}.1'
  if os.path.exists(previous_plain):
    with open(previous_plain, 'rb') as f_in, gzip.open(f'{base}.2.gz', 'wb') as f_out:
      shutil.copyfileobj(f_in, f_out)
    os.remove(previous_plain)
  os.rename(source, previous_plain)

logger = logging.getLogger()
logger.setLevel(level)
log_format = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

file_handler = logging.handlers.TimedRotatingFileHandler(
  filename='newtide.log', when='midnight', interval=1, backupCount=0)
file_handler.rotator = _cascade_rotate
file_handler.setFormatter(log_format)
logger.addHandler(file_handler)

console = logging.StreamHandler()
console.setLevel(level)
console.setFormatter(log_format)
logger.addHandler(console)

logging.info('tide.py initializing')

sunny = tidehelper.SunTime()
cons = tidehelper.Constants()
state = tidehelper.TideState()
notify = tidehelper.Notify(cons)
val = tidehelper.ValType()
visits = tidehelper.DailyVisitReport("/var/log/apache2/access.log.1")
getwx = tideget.GetWeather(cons, val, notify)
db = tidedatabase.DbManage(cons)
getnoaa = tideget.GetNOAA(cons, val)
predict = tidepredict.TidePredict(cons, db)
alerts = tidealerts.TideAlerts(cons, db, notify)
wxhtml = tidewxhtml.CreateWxHTML(cons)

def station_config_exit(text):
    """Stop tide.py on a station configuration error: logged, printed and
    emailed to the admins. Exits with status 0 so tide.service
    (Restart=on-failure) doesn't restart it every 30 seconds into the
    same error."""
    text = f'tide.py not started -- station configuration error: {text}'
    logging.error(text)
    print(text)
    for email_recip in cons.ADMIN_EMAIL:
        if email_recip == None:
            continue
        email_headers = "\r\n".join(["From: " + cons.BREVO_ADDRESS,
          f"Subject: {cons.STATION_LOCATION} Tide Station Alert Message",
          "To: "+email_recip, "MIME-Versiion:1.0", "Content-Type:text/html"])
        notify.send_email(email_recip, email_headers, text, 0)
    sys.exit(0)

#
# Tide sensor slots 1-3: each slot's type (lora/note/cloud/blank) comes
# from tide.env's STATION<n>_TYPE and is fixed until tide.py restarts.
# Only the readers the configured types need are created: the serial
# ports only with a 'lora' slot, the Notehub receiver (port 8088) only
# with a 'note' slot. A station uses Notehub or InfluxDB Cloud, never
# both -- see tidesensors.py.
#
try:
    station_types, type_notes = tidesensors.resolve_station_types(
      getattr(cons, 'STATION_TYPES', {}), db.fetch_iparams())
    station_mode = tidesensors.station_mode(station_types)
    tidesensors.check_station_config(station_types, cons)
except tidesensors.StationConfigError as errmsg:
    station_config_exit(str(errmsg))
for note in type_notes:
    logging.warning(note)
logging.info(f'Sensor slot types {station_types}, mode {station_mode}')
sensor_ctx = tidesensors.SensorContext(cons, db, alerts, station_types)
sensor = (tideget.ReadSensor(cons, val)
  if 'lora' in station_types.values() else None)
if cons.LORA_TRACE:
    logging.warning(
      f'LORA_TRACE: slot types {station_types}, SERIAL_PORTS '
      f'{cons.SERIAL_PORTS}, sensor IDs {cons.STATION_SENSOR_IDS}, '
      + (f'ports open {sorted(sensor.ports)}' if sensor else
         "no LoRa reader (no slot has STATION<n>_TYPE='lora')"))
note_receiver = (NotehubReceiver(cons, sensor_ctx)
  if station_mode == 'note' else None)
cloud_reader = (tidecloud.CloudReader(cons, sensor_ctx)
  if station_mode == 'cloud' else None)
# Readings tide.py reads from the cloud are never synced back up to it.
db.cloud_read_slots = set(sensor_ctx.slots_of_type('cloud'))

class Tide:
    """The Tide class is the primary tide station processor and scheduler"""
    def __init__(self):
        for pid in os.listdir('/proc'):
            if not pid.isdigit():
                continue

            with open(f'/proc/{pid}/cmdline', 'r') as f:
                cmdline = f.read()

            if 'tidemonitor.py' in cmdline:
                print ('tide.py cannot be run concurrently with tidemonitor.py')
                exit()

        self.current_time = datetime.now()
        self.message_time = datetime.strftime(
          self.current_time, cons.TIME_FORMAT)
        self.display = None
        self.newtime = 0
        self.last_ndbc_time = self.current_time
        self.last_alert_time = self.current_time
        self.last_weather_time = self.current_time
        self.last_station1_time = self.current_time
        self.last_station2_time = self.current_time
        self.last_station3_time = self.current_time
        self.last_db_copy_time = self.current_time
        self.last_cloud_sync_time = self.current_time
        self.main_loop_count = 0
        # Set once the admins have been told local InfluxDB is refusing
        # writes, so they get one alert and one all-clear per outage.
        self.local_write_alerted = False
        # Clock hour of the last NWS forecast fetch: fetched on the first
        # once-a-minute pass of each new hour (see main()).
        self.wx_hour = None
        state.debug = 0
        self.tide1 = 0
        self.tide2 = 0
        self.tide_ft = 99
        self.tide_init = False
        self.weather = {}
        self.ndbc_data = {}
        self.weather_retry = False
        self.ndbc_retry = False
        self.save_the_day = datetime.strftime(self.current_time, "%d")
        self.rain_day = datetime.strftime(self.current_time, "%d")
        self.iparams_dict = db.fetch_iparams()
        self.visit = False
        self.sensor_readings = {}
        self.sensor_read_list = []
        # True while the active station has had no reading with a tide
        # level in the 24 hours fetch_tide() covers, so that is logged
        # once when it starts and once when readings return, rather than
        # failing every minute.
        self.no_readings = False
        self.station_oos = False # Station out of service
        self.stationid = self.iparams_dict.get('stationid')
        self.station1cal = self.iparams_dict.get('station1cal')
        self.station2cal = self.iparams_dict.get('station2cal')
        self.station3cal = self.iparams_dict.get('station3cal')
        self.s1enable = self.iparams_dict.get('s1enable')
        self.s2enable = self.iparams_dict.get('s2enable')
        self.s3enable = self.iparams_dict.get('s3enable')
        if self.stationid == 1:
            self.stationcal = self.station1cal
        elif self.stationid == 2:
            self.stationcal = self.station2cal
        elif self.stationid == 3:
            self.stationcal = self.station3cal
        self.stype = station_types.get(self.stationid)
        self.influx_duration = '-24h'
        if cloud_reader:
            # First cloud read (catching up since the newest local
            # reading) right away, not a minute from now.
            sensor_ctx.refresh(
              {1: self.station1cal, 2: self.station2cal, 3: self.station3cal},
              {1: self.s1enable, 2: self.s2enable, 3: self.s3enable},
              self.stationid, {}, {}, None, None,
              self.iparams_dict.get('debug'))
            cloud_reader.start_query()
        state.debug = self.iparams_dict.get('debug')
        self.tide_only = self.iparams_dict.get('tide_only')
        display_date_and_time = sunny.get_suntimes(cons, db)
        self.sunrise = display_date_and_time[3]
        self.sunset = display_date_and_time[4]
        self.html = tidehtml.CreateHTML(cons, self.tide_only)
        self.tide_list = []
        #
        # Extract the value of the test argument, if specified. This will be
        # used to determine the test cases to be run on various modules.
        #
        for arg in sys.argv:
            if "=" in arg:
                name, value = arg.split("=", 1)
                if name == "test":
                    state.test_mode = int(value)
        if 'notk' in sys.argv:
            self.tk_mode = False
        else:
            self.tk_mode = True
        if self.tk_mode:
            import tidedisplay
            self.display = tidedisplay.TideDisplay(self.stationid, cons, self.tide_only, state)
            self.display.master.title(
              f"{cons.STATION_LOCATION} Tide Monitor Panel "+
              display_date_and_time[0]+" "+chr(8211)+" Sunrise: "+display_date_and_time[1]+
              " "+chr(8211)+" Sunset: "+display_date_and_time[2])
            state.title_bar = (
              f"{cons.STATION_LOCATION} "+
              display_date_and_time[0]+" "+chr(8211)+" Sunrise: "+display_date_and_time[1]+
              " "+chr(8211)+" Sunset: "+display_date_and_time[2])
            self.main()
        text = f'Tide Station startup at {self.message_time}'
        for twilio_phone_recipient in cons.ADMIN_TEL_NBRS:
            if twilio_phone_recipient == None:
                continue
            notify.send_SMS(twilio_phone_recipient, text, state.debug, cons.STATION_LOCATION)
        for email_recip in cons.ADMIN_EMAIL:
            if email_recip == None:
                continue
            email_recipient = email_recip
            email_headers = ["From: " + cons.BREVO_ADDRESS,
              F"Subject: {cons.STATION_LOCATION} Tide Station Alert Message", "To: "
              +email_recipient,"MIME-Versiion:1.0",
              "Content-Type:text/html"]
            email_headers =  "\r\n".join(email_headers)
            notify.send_email(email_recipient, email_headers, text, state.debug,)
        if cons.WX_SERVICE == 'wxund':
            self.weather = getwx.weather_underground(self.tide_only)
        elif cons.WX_SERVICE == 'openwx':
            self.weather = getwx.open_weather_map('minute', self.tide_only)
        if self.weather:
            db.insert_weather(self.weather)
            wxhtml.wxproc(self.iparams_dict)
            self.wx_hour = datetime.now().hour
        self.ndbc_data = getwx.read_NDBC_station(self.tide_only)
        if self.ndbc_data:
            db.insert_ndbc_data(self.ndbc_data, True, getwx.ndbc_history)
        if self.display:
            self.display.update(self.weather, self.ndbc_data)
        if 'noaa' in sys.argv:
            noaa_tide = getnoaa.noaa_tide()
            if noaa_tide:
                db.insert_tide_predicts(noaa_tide)
        predict_list = predict.tide_predict()
        self.sensor_read_list = []
        tide_list = []
        tide_list, self.sensor_read_list = db.fetch_tide(
          self.stationid, self.stationcal, self.influx_duration)            
        if tide_list:
            self.process = tideprocess.ProcTide(tide_list)
            self.tide_list = self.process.get_tide_list()

        if predict_list and self.tide_list and self.display:
            self.display.tide(predict_list, tide_list)
        if self.display:
            self.display.master.mainloop()
        else:
            self.notk_loop()

    def main(self):
        """The primary scheduling loop"""
        self.current_time = datetime.now()
        self.message_time = datetime.strftime(self.current_time, cons.TIME_FORMAT)
        current_day = datetime.strftime(self.current_time, "%d")
        current_minute = datetime.strftime(self.current_time, "%M")
        if self.display:
            #
            # If in the tkinter display mode, apply timing correction
            # to the next scheduled iteration, as required.
            #
            correction = 0
            if self.newtime == 0:
                self.display.master.after(5000, self.main)
                self.newtime = self.current_time + timedelta(seconds=5)
            else:
                tdelta = self.current_time - self.newtime
                # Use total_seconds() rather than reading .seconds/
                # .microseconds directly -- for a NEGATIVE tdelta (e.g.
                # an NTP clock adjustment moving the system clock
                # backward), timedelta normalizes those fields to large
                # positive "wrap-around" values (the sign lives in
                # .days instead), which previously produced a wildly
                # wrong correction value.
                correction = int(tdelta.total_seconds()*1000)
                # Clamp so a large correction (e.g. from a slow cycle
                # caused by a stalled sensor/Notecard read) can never
                # drive the next delay to zero or negative, which would
                # otherwise fire back-to-back with no gap at all.
                next_delay = max(100, 5000-correction)
                self.display.master.after(next_delay, self.main)
                self.newtime = self.newtime + timedelta(seconds=5)                

        try:
            self.main_loop_count += 1
            #
            # The task scheduler operates as a loop that executes once every
            # five seconds. The tide sensor is read every iteration. Other tasks
            # such as reading data or weather inputs from the web or access to
            # the databases are scheduled at different intervals during
            # each minute to distribute CPU time and to avoid database access
            # conflicts. NOAA tide predictions are updated daily.
            #
            # Read sensor data on serial ports and write to databases
            #
            station_cal = {1: self.station1cal, 2: self.station2cal,
                            3: self.station3cal}
            # Current calibration, enable flags (shut-off valves), active
            # slot and weather for the readers below, so the Notehub (and
            # cloud) readers can store readings and run per-reading alert
            # checks without their own sqlite3 access.
            sensor_ctx.refresh(station_cal,
              {1: self.s1enable, 2: self.s2enable, 3: self.s3enable},
              self.stationid, self.weather, self.ndbc_data, self.sunrise,
              self.sunset, state.debug)
            if sensor:
                for port in cons.SERIAL_PORTS:
                    sensor_packet = sensor.read_sensor(port)
                    # Only stored for a slot tide.env sets as 'lora' and
                    # iparams has enabled.
                    if not sensor_packet:
                        continue
                    slot = sensor_packet.get('S')
                    if not sensor_ctx.accepts(slot, 'lora'):
                        if cons.LORA_TRACE:
                            logging.warning(
                              f'LORA_TRACE: slot {slot} not accepted: type '
                              f'{sensor_ctx.types.get(slot)!r}, enabled '
                              f'{sensor_ctx.enabled.get(slot)}')
                        continue
                    if sensor_ctx.is_phantom(slot, sensor_packet):
                        # Stored without its distance, so battery, signal
                        # and counts are still recorded.
                        sensor_packet = sensor_ctx.without_distance(sensor_packet)
                        if cons.LORA_TRACE:
                            logging.warning(f'LORA_TRACE: slot {slot} phantom, '
                                            f'storing without distance')
                    cal = station_cal.get(slot)
                    if cal is not None:
                        sensor_packet['H'] = cal
                    sensor_packet['L'] = 'lora'
                    outcome = db.insert_tide(sensor_packet)
                    if cons.LORA_TRACE:
                        logging.warning(
                          f'LORA_TRACE: slot {slot} calibration {cal}, '
                          f'insert_tide: {outcome}')
            # Notecard readings: each one stored, and the active slot's
            # checked for alerts at its own time, inside poll() -- see
            # tidesensors.ingest_records().
            if note_receiver:
                note_receiver.poll()
            # Cloud readings: whatever the background query (started at
            # the top of each minute, below) has returned, stored and
            # alert-checked the same way -- see tidecloud.py.
            if cloud_reader:
                cloud_reader.poll()

            if self.main_loop_count == 2 and int(current_minute) % 5 == 0: 
                #
                # Local weather is updated on the hour and every five minutes
                #
                if self.rain_day != current_day:
                    self.rain_day = current_day
                    phase = 'day'
                elif int(current_minute) == 0:
                    phase = 'hour'
                else:
                    phase = 'minute'                
                self.ndbc_data = {}
                self.last_weather_time = self.current_time
                if cons.WX_SERVICE == 'wxund':
                    self.weather = getwx.weather_underground(self.tide_only)
                elif cons.WX_SERVICE == 'openwx':
                    self.weather = getwx.open_weather_map(phase, self.tide_only)
                if self.weather:
                    self.weather_retry = False
                    db.insert_weather(self.weather)
                    if self.display:
                        self.display.update(self.weather, self.ndbc_data)
                else:
                    self.weather_retry = True

            if self.main_loop_count == 3:
                valkeys = db.fetch_userpass()
                if valkeys:
                    for valkey in valkeys:
                        #print (str(valkey[0]),valkey[1])
                        try:
                            valtime = datetime.strptime(valkey[0],'%Y-%m-%d %H:%M:%S.%f')
                        except (TypeError, ValueError) as errmsg:
                            logging.warning('main: could not parse dtime for pending registration, skipping row: '+str(errmsg), exc_info=True)
                            continue
                        if self.current_time >= valtime+timedelta(minutes=10):
                            db.update_userpass(valkey[1], valkey[2], valkey[3])

            if (self.main_loop_count == 4 and (self.ndbc_retry or
              self.current_time >= self.last_ndbc_time + timedelta(minutes=30))):
                #
                # The marine observation is updated every 30 minutes
                #
                self.last_ndbc_time = self.current_time
                self.ndbc_data = getwx.read_NDBC_station(self.tide_only)
                if self.ndbc_data:
                    db.insert_ndbc_data(self.ndbc_data, False, getwx.ndbc_history)
                    self.ndbc_retry = False
                else:
                    self.ndbc_retry = True

            if (self.main_loop_count == 5 and self.current_time.hour == 7 and
                not self.visit):
                #
                # Webpage visit reports are sent to admin every day at 07:00
                #
                self.send_visit_report()

            if (self.main_loop_count == 6 and self.save_the_day != current_day):
                #
                # The display title bar and NOAA tide predictions are update daily
                #
                self.visit = False
                self.save_the_day = current_day
                display_date_and_time = sunny.get_suntimes(cons, db)
                self.sunrise = display_date_and_time[3]
                self.sunset = display_date_and_time[4]
                if self.display:
                    self.display.master.title(f"{cons.STATION_LOCATION} Tide Monitor Panel "+
                      display_date_and_time[0]+" "+chr(8211)+" Sunrise: "+display_date_and_time[1]+
                      " "+chr(8211)+" Sunset: "+display_date_and_time[2])
                state.title_bar = (
                  f"{cons.STATION_LOCATION} "+
                  display_date_and_time[0]+" "+chr(8211)+" Sunrise: "+display_date_and_time[1]+
                  " "+chr(8211)+" Sunset: "+display_date_and_time[2])
                noaa_tide = getnoaa.noaa_tide()
                if noaa_tide:
                    db.insert_tide_predicts(noaa_tide)

            if (self.main_loop_count == 7 and self.current_time.minute % 20 == 0 and 
              self.current_time > self.last_db_copy_time):
                #
                # SQLite3 database is copied every 20 minutes for post processing 
                #
                self.last_db_copy_time = self.current_time
                os.system(f'cp {cons.SQL_PATH} {cons.SQL_COPY}')            

            if self.main_loop_count == 8:
                #
                # Check the mail spool directory once per minute for pending
                # outbound email requests written by the alert-portal CGI
                # scripts (password reset, alert signup confirmation, etc.).
                # The CGI scripts no longer hold email credentials or send
                # mail themselves -- see process_mailspool() in tidehelper.py.
                #
                notify.process_mailspool(state.debug)

            if (self.main_loop_count == 9 and self.current_time.minute % 15 == 2 and
              self.current_time > self.last_cloud_sync_time):
                #
                # Sync unsynced local InfluxDB readings to InfluxDB Cloud every
                # 15 minutes, offset to :02 past the hour (rather than :00) to
                # avoid contending with weather/NDBC processing which also runs
                # at minute zero. Local-first design: this never blocks or
                # affects local writes -- see sync_influxdb_cloud() in
                # tidedatabase.py for the retry/failure behavior.
                #
                self.last_cloud_sync_time = self.current_time
                db.sync_influxdb_cloud()

            if self.main_loop_count >= 12:

                #print (self.message_time+' One minute processing')
                self.main_loop_count = 0
                self.check_local_writes()
                # Start this minute's InfluxDB Cloud read on its background
                # thread; poll() picks up the results on the next passes.
                if cloud_reader:
                    cloud_reader.start_query()
                # Reset every cycle so a stale value from a previous minute
                # can never be mistaken for a fresh reading -- see the
                # check_alerts() call below, which now depends on this
                # actually meaning "the active station reported something
                # new this minute", not just "since tide.py started".
                self.tide_ft = 99
                self.iparams_dict = db.fetch_iparams()
                self.stationid = self.iparams_dict.get('stationid')
                self.station1cal = self.iparams_dict.get('station1cal')
                self.station2cal = self.iparams_dict.get('station2cal')
                self.station3cal = self.iparams_dict.get('station3cal')
                self.s3enable = self.iparams_dict.get('s3enable')
                self.s1enable = self.iparams_dict.get('s1enable')
                self.s2enable = self.iparams_dict.get('s2enable')
                if self.stationid == 1:
                    self.stationcal = self.station1cal
                elif self.stationid == 2:
                    self.stationcal = self.station2cal
                elif self.stationid == 3:
                    self.stationcal = self.station3cal
                self.stype = station_types.get(self.stationid)
                state.debug = self.iparams_dict.get('debug')
                self.tide_only = self.iparams_dict.get('tide_only')
                predict_list = predict.tide_predict()
                tide_list = []
                self.sensor_read_list = []
                if getattr(self, f's{self.stationid}enable'):

                    tide_list, self.sensor_read_list = db.fetch_tide(
                      self.stationid, self.stationcal, self.influx_duration)
                    volts = 0
                    rssi = 0
                    if not self.sensor_read_list:
                        # Nothing with a tide level in the last 24 hours:
                        # a sensor or receiver down that long, a phantom
                        # spell, or a failed query (logged by fetch_tide).
                        # The display and web page show no measured tide,
                        # alerts wait (tide_ft stays 99), and the out-of-
                        # service check below sees the station as silent.
                        if not self.no_readings:
                            logging.warning(
                              f'Station {self.stationid}: no readings with a '
                              f'tide level in the last 24 hours')
                            self.no_readings = True
                        self.tide_list = []
                    elif self.no_readings:
                        logging.warning(
                          f'Station {self.stationid}: readings resumed')
                        self.no_readings = False
                    if self.sensor_read_list:
                        try:
                            self.sensor_readings = self.sensor_read_list[len(self.sensor_read_list)-1]
                            tide_time = self.sensor_readings.get("T")
                            tide_mm = self.sensor_readings['R']
                            station = self.sensor_readings['S']
                            volts = self.sensor_readings['V']/1000
                            rssi = self.sensor_readings['P']
                            if station == 1:
                                self.last_station1_time = self.current_time
                                if self.stationid == 1:
                                    if self.display:
                                        self.display.station_battery_voltage_tk_var.set(
                                          str(volts))
                                        self.display.station_signal_strength_tk_var.set(
                                          str(rssi))
                                    self.tide_ft = round(self.station1cal-tide_mm/304.8, 2)
                                    self.station_oos = False
                            elif station == 2:
                                self.last_station2_time = self.current_time
                                if self.stationid == 2:
                                    if self.display:
                                        self.display.station_battery_voltage_tk_var.set(
                                          str(volts))
                                        self.display.station_signal_strength_tk_var.set(
                                          str(rssi))
                                    self.tide_ft = round(self.station2cal-tide_mm/304.8, 2)
                                    self.station_oos = False
                            elif station == 3:
                                self.last_station3_time = self.current_time
                                if self.stationid == 3:
                                    if self.display:
                                        self.display.station_battery_voltage_tk_var.set(
                                          str(volts))
                                        self.display.station_signal_strength_tk_var.set(
                                          str(rssi))
                                    self.tide_ft = round(self.station3cal-tide_mm/304.8, 2)
                                    self.station_oos = False
                            if self.tide_ft != 99:
                                # self.process is only created at startup when
                                # there were already readings; a station that
                                # started with none (new, or after an outage)
                                # creates it with its first readings here.
                                if getattr(self, 'process', None) is None:
                                    self.process = tideprocess.ProcTide(tide_list)
                                    self.tide_list = self.process.get_tide_list()
                                else:
                                    self.tide_list = self.process.update_tide_list(
                                      tide_list)
                                  #self.tide_list, self.tide_ft, tide_time)
                        except Exception as errmsg:
                            pass
                            print (str(errmsg))
                            logging.warning(str(errmsg), exc_info=True)

                if self.display:
                    self.display.active_station_tk_var.set(str(self.stationid))
                    self.display.tide(predict_list, self.tide_list)
                if not self.tide_only:
                    self.ndbc_data = db.fetch_ndbc()
                    if self.display:
                        self.display.update(self.weather, self.ndbc_data)
                if self.current_time.hour != self.wx_hour:
                    # Once per clock hour, on the first pass of the hour.
                    # Checking for minute 00 instead could skip an hour
                    # when a slow cycle moved this pass from :59 to :01.
                    self.wx_hour = self.current_time.hour
                    wxhtml.wxproc(self.iparams_dict)
                if self.sensor_read_list:
                    last_sensor_read = self.sensor_read_list[len(self.sensor_read_list)-1]
                else:
                    last_sensor_read = None
                self.html.create(self.weather, self.ndbc_data, predict_list,
                  self.tide_list, self.iparams_dict, last_sensor_read)
                cur_station = self.stationid
                alt_station = 2 if self.stationid == 1 else 1
                if (not self.station_oos and ((self.stationid == 1 and self.current_time >
                  self.last_station1_time + timedelta(minutes=5)) or
                  (self.stationid == 2 and self.current_time >
                  self.last_station2_time + timedelta(minutes=5)))):
                    self.station_oos = True
                    msgsuff = ''
                    if ((alt_station == 1 and self.s1enable) or
                      (alt_station == 2 and self.s2enable)):
                        self.stationid = alt_station
                        db.update_stationid(alt_station)
                        msgsuff = f', switching to Station {str(alt_station)}'
                    text = (self.message_time+f' Station {cur_station} has not reported in '+
                      f'over 5 minutes{msgsuff}')
                    for twilio_phone_recipient in cons.ADMIN_TEL_NBRS:
                        if twilio_phone_recipient == None:
                            continue
                        notify.send_SMS(twilio_phone_recipient, text, state.debug, cons.STATION_LOCATION)
                    for email_recip in cons.ADMIN_EMAIL:
                        if email_recip == None:
                            continue
                        email_recipient = email_recip
                        email_headers = ["From: " + cons.BREVO_ADDRESS,
                          f"Subject: {cons.STATION_LOCATION} Tide Station Alert Message", "To: "
                          +email_recipient,"MIME-Versiion:1.0",
                          "Content-Type:text/html"]
                        email_headers =  "\r\n".join(email_headers)
                        notify.send_email(email_recipient, email_headers, text,
                          state.debug)                    
                    self.last_station1_time = self.current_time
                    self.last_station2_time = self.current_time
                    self.last_station3_time = self.current_time
                if self.tide_ft != 99 and self.stype == 'lora':
                    alerts.check_alerts(self.tide_ft, self.weather,
                      self.ndbc_data, self.sunrise, self.sunset, state.debug,
                      self.stationid)
        except Exception as errmsg:
            logging.warning('main() loop body: '+str(errmsg), exc_info=True)

    def notk_loop(self):
        interval = 5.0
        next_time = time.monotonic()
        while True:
            next_time += interval
            self.main()
            delay = next_time - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                pass

    # Minutes local InfluxDB must have refused every write before the
    # admins are alerted: long enough to ride out an InfluxDB restart.
    LOCAL_WRITE_ALERT_MINUTES = 15

    def check_local_writes(self):
        """Once a minute: alert the admins (email and SMS) when local
        InfluxDB has refused every write for LOCAL_WRITE_ALERT_MINUTES,
        and again when writes work again. While it refuses them no
        readings are stored, and the display and web page run dry."""
        failure = db.local_write_failure()
        if failure:
            since, error, count = failure
            if (not self.local_write_alerted and datetime.now() - since >=
              timedelta(minutes=self.LOCAL_WRITE_ALERT_MINUTES)):
                self.local_write_alerted = since
                text = (f'{self.message_time} Local InfluxDB has refused every '
                  f'write since {datetime.strftime(since, cons.TIME_FORMAT)} '
                  f'({count} refused): no readings are being stored. '
                  f'Last error: {error[:300]}')
                logging.error(text)
                self.notify_admins(text)
        elif self.local_write_alerted:
            since = self.local_write_alerted
            self.local_write_alerted = False
            text = (f'{self.message_time} Local InfluxDB is storing readings '
              f'again (writes had failed since '
              f'{datetime.strftime(since, cons.TIME_FORMAT)})')
            logging.info(text)
            self.notify_admins(text)

    def notify_admins(self, text):
        """Send text to every admin by SMS and email."""
        for twilio_phone_recipient in cons.ADMIN_TEL_NBRS:
            if twilio_phone_recipient == None:
                continue
            notify.send_SMS(twilio_phone_recipient, text, state.debug,
              cons.STATION_LOCATION)
        for email_recip in cons.ADMIN_EMAIL:
            if email_recip == None:
                continue
            email_headers = "\r\n".join(["From: " + cons.BREVO_ADDRESS,
              f"Subject: {cons.STATION_LOCATION} Tide Station Alert Message",
              "To: "+email_recip, "MIME-Versiion:1.0", "Content-Type:text/html"])
            notify.send_email(email_recip, email_headers, text, state.debug)

    def send_visit_report(self):

        self.visit = True
        visits_text = visits.get_daily_report()
        if visits_text is None:
            # No visits to any tracked page: no report.
            logging.info('Daily visit report: no visits, nothing sent')
            return
        email_message = (self.message_time+
          "\n"+visits_text)
        for email_recip in cons.ADMIN_EMAIL:
            if email_recip == None:
                continue
            email_recipient = email_recip
            email_headers = ["From: " + cons.BREVO_ADDRESS,
              f"Subject: {cons.STATION_LOCATION} Tide Station Visits", "To: "
              +email_recipient,"MIME-Versiion:1.0",
              "Content-Type:text/html"]
            email_headers =  "\r\n".join(email_headers)
            notify.send_email(email_recipient, email_headers,
              email_message, state.debug,)

        text_message = (self.message_time+
          "\n"+visits_text)
        for twilio_phone_recipient in cons.ADMIN_TEL_NBRS:
            if twilio_phone_recipient == None:
                continue
            notify.send_SMS(twilio_phone_recipient, text_message, state.debug, cons.STATION_LOCATION)
#
# Start the ball rolling
#
tide = Tide()
