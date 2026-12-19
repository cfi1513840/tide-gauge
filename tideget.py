"""tideget.py

Everything the tide station reads from an external source that isn't
InfluxDB: three independent classes with no shared state.

  - GetWeather: current-conditions weather (OpenWeatherMap is the
    active provider; Weather Underground and WeatherLink also
    implemented but disabled via WX_SERVICE config, left in place
    rather than removed) plus NDBC buoy data (wave height/period,
    water temperature). Tracks consecutive failures per source and
    emails/texts an admin alert after 5 in a row, then a "restored"
    notice once a read succeeds again.
  - GetNOAA: fetches NOAA CO-OPS tide predictions for the station's
    configured NOAA gauge, used both for the local display and as the
    baseline tidealerts.py compares live readings against.
  - ReadSensor: reads and validates raw LoRa packets over serial
    (USB0/USB1). Rejects a packet outright if any field fails a
    format/range check (e.g. a value with a dropped digit) or if a
    contiguous run of fields is missing entirely (a low-signal
    transmission can drop a whole span of fields while what survives
    still individually looks valid) -- this is a data-integrity
    check on the raw packet itself, separate from and upstream of
    tidedatabase.py's outlier check on the computed tide value. Also
    tags each LoRa reading with its Sensor ID by station-number
    lookup, since LoRa packets (unlike Notecard's) don't carry one
    natively.
"""
from datetime import datetime, timedelta
import json
import requests
import socket
import re
import time
import serial
import urllib3.util.connection
import logging
import math
import feedparser
import logging
import wget
import os
import subprocess
import pytz

class GetWeather:
    def __init__(self, cons, val, notify):
        self.cons = cons
        self.val = val
        self.notify = notify
        self.wx_und_report_flag = 0
        self.wx_opn_report_flag = 0
        self.wx_link_report_flag = 0
        self.wx_und_error_count = 0
        self.wx_opn_error_count = 0
        self.wx_link_error_count = 0
        self.last_baro = 0
        self.local_tz = pytz.timezone('America/New_york')
        self.NDBC_report_flag = 0
        self.NDBC_error_count = 0
        # Every observation in the first NDBC station's realtime2 file
        # (about 45 days), one dict per buoy report, set by
        # read_NDBC_station() for DbManage.insert_ndbc_data() to keep as
        # history in the ndbcdata table.
        self.ndbc_history = []
        self.rain_24h = 0.0
        # Sources whose newest observation was too old at the last read
        # (see _too_old), so a stale spell is logged once, not every read.
        self._stale_sources = set()
        current_time = datetime.now()
        self.message_time = current_time.strftime(
          self.cons.TIME_FORMAT)
       
    # Current conditions older than this are not shown or used for alerts:
    # the weather station (or the service) has stopped updating, and its
    # last reading would otherwise stay on the display indefinitely.
    WEATHER_MAX_AGE = timedelta(hours=2)

    def _too_old(self, source, obs_dt):
        """True if obs_dt (local, naive) is older than WEATHER_MAX_AGE.
        Logs when a source goes stale and when it is current again."""
        if obs_dt is None:
            return False
        age = datetime.now() - obs_dt
        if age > self.WEATHER_MAX_AGE:
            if source not in self._stale_sources:
                self._stale_sources.add(source)
                logging.warning(
                  f'{source}: newest observation is from '
                  f'{obs_dt:%Y-%m-%d %H:%M} ({age.total_seconds()/3600:.1f} h '
                  f'old); current weather not shown until it updates')
            return True
        if source in self._stale_sources:
            self._stale_sources.discard(source)
            logging.warning(f'{source}: observations current again')
        return False

    def weather_underground(self, tide_only):
        #print ('getting wx underground')
        if tide_only: return {}
        """Method to get Weather Underground observations for the local area"""
        current_time = datetime.now()
        self.message_time = current_time.strftime(
          self.cons.TIME_FORMAT)
        try:
            wxundurl = ('https://api.weather.com/v2/pws/observations/'+
                    f'current?stationId={self.cons.WX_UND_STATION_ID}&'+
                    'format=json&units=e&'+
                    f'apiKey={self.cons.WEATHER_UNDERGROUND_API}')
            #print('requesting data from wx und url')
            response = requests.get(wxundurl, timeout=10)
        except Exception as errmsg:
            if not self.wx_und_report_flag and self.wx_und_error_count > 2:
                self.wx_und_report_flag = True
                pline = ('Network read failure '+
                  'requesting Weather Underground data\n'+str(errmsg))
                logging.warning(pline)
            self.wx_und_error_count += 1
            if self.wx_und_error_count == 5:
                self.report_error('Weather Underground')
            return {}
        if str(response) != '<Response [200]>':
            if not self.wx_und_report_flag and self.wx_und_error_count > 2:
                self.wx_und_report_flag = True
                pline = ('Error response from '+
                  'Weather Underground network request\n'+str(response))
                logging.warning(pline)
            self.wx_und_error_count += 1
            if self.wx_und_error_count == 5:
                self.report_error('Weather Underground')
            return {}
        #
        # Log and print success message if error previously reported
        #
        if self.wx_und_report_flag:
            self.wx_und_report_flag = False
            pline = (
              'Successful Weather Underground data request\n'+str(response))
            logging.info(pline)
        #
        # Also provide email and text message success notification if required
        #
        if self.wx_und_error_count >= 5:
            self.report_success(self.wx_und_error_count, 'Weather Underground')
        self.wx_und_error_count = 0
        #
        # Process json response from weather underground query.
        # Validate parameter formats and set corresponding local variables
        #
        try:
            result=response.json()
            #print (str(result))
            """ for testing, read data from file
              with open('wxresponse.json', 'r') as file:
                result = json.load(file)
              """
            dumpedic = json.dumps(result)
            loadedic = json.loads(dumpedic)
            observations = loadedic['observations']
            obs_time  = ''
            this_time = None
            try:
                this_time = datetime.strptime(observations[0]['obsTimeLocal'], "%Y-%m-%d %H:%M:%S")
                obs_time = datetime.strftime(this_time, '%b %d, %Y %H:%M')
            except:
                print (observations[0]['obsTimeLocal'])
                #pass
            if self._too_old('Weather Underground', this_time):
                return {}
            weather = {
              'temperature': self.val.var_type(observations[0]['imperial']['temp'], float),
              'humidity': self.val.var_type(observations[0]['humidity'], int),
              'baro': round(self.val.var_type(observations[0]['imperial']['pressure'], float),2),
              'dewpoint': self.val.var_type(observations[0]['imperial']['dewpt'], int),
              'wind_speed': self.val.var_type(observations[0]['imperial']['windSpeed'], int),
              'wind_direction_degrees': self.val.var_type(observations[0]['winddir'], int),
              'rain_rate': self.val.var_type(observations[0]['imperial']['precipRate'], float),
              'rain_today': self.val.var_type(observations[0]['imperial']['precipTotal'], float),
              'wind_gust': self.val.var_type(observations[0]['imperial']['windGust'], int),
              'obs_time': obs_time
              }
            weather['wind_direction_symbol'] = self.deg_to_direction(
                weather['wind_direction_degrees'])
            baro = weather['baro']

            if self.last_baro == 0:
                self.last_baro = baro
                weather['baro_trend'] = 0
            else:
                weather['baro_trend'] = round(baro-self.last_baro, 2)
                self.last_bar = baro
            return weather
        except Exception as errmsg:
            logging.warning(errmsg, exc_info=True)

    def open_weather_map(self, phase, tide_only):
        #print ('getting open_weather_map')
        if tide_only: return {}
        """Method to get OpenWeatherMap observations for the local area"""
        current_time = datetime.now()
        self.message_time = current_time.strftime(
          self.cons.TIME_FORMAT)
        try:
            wxurl = (f'{self.cons.WX_OPEN_URL}'+
              f'lat={self.cons.STATION_LATITUDE}&lon={self.cons.STATION_LONGITUDE}&'+
              f'units=imperial&appid={self.cons.OPEN_WEATHERMAP_API}')
            response = requests.get(wxurl, timeout=10)
            #print (str(response))
        except Exception as errmsg:
            if not self.wx_opn_report_flag and self.wx_opn_error_count > 2:
                self.wx_opn_report_flag = True
                pline = ('Network read failure '+
                  'requesting OpenWeatherMap data\n'+str(errmsg))
                logging.warning(pline)
            self.wx_opn_error_count += 1
            if self.wx_opn_error_count == 5:
                self.report_error('OpenWeatherMap')
            return {}
        if str(response) != '<Response [200]>':
            if not self.wx_und_report_flag and self.wx_opn_error_count > 2:
                self.wx_und_report_flag = True
                pline = ('Error response from '+
                  'OpenWeatherMap network request\n'+str(response))
                logging.warning(pline)
            self.wx_opn_error_count += 1
            if self.wx_opn_error_count == 5:
                self.report_error('OpenWeatherMap')
            return {}
        #
        # Log and print success message if error previously reported
        #
        if self.wx_opn_report_flag:
            self.wx_opn_report_flag = False
            pline = (
              'Successful OpenWeatherMap data request\n'+str(response))
            logging.info(pline)
        #
        # Also provide email and text message success notification if required
        #
        if self.wx_opn_error_count >= 5:
            self.report_success(self.wx_opn_error_count, 'OpenWeatherMap')
        self.wx_opn_error_count = 0
        #
        # Extract weather parameters from OpenWeatherMap json response
        #
        weather = {
          'temperature': '',
          'humidity': '',
          'baro': '',
          'dewpoint': '',
          'wind_speed': '',
          'wind_direction_degrees': '',
          'rain_rate': '',
          'rain_today': 0,
          'wind_gust': '',
          'wind_direction_symbol': '',
          'obs_time': ''
          }        
        try:
            result=response.json()
            dumpedic = json.dumps(result)
            loadedic = json.loads(dumpedic)
            main = loadedic['main']
            dtime = loadedic['dt']
            if 'wind' in loadedic:
                wind = loadedic['wind']
                if 'speed' in wind:
                    weather['wind_speed'] = round(wind['speed'])
                if 'gust' in wind:                
                    weather['wind_gust'] = round(wind['gust'])
                if 'deg' in wind:
                    weather['wind_direction_degrees'] = wind['deg']
                    weather['wind_direction_symbol'] = self.deg_to_direction(
                      weather['wind_direction_degrees'])
            if 'rain' in loadedic:
                rain = loadedic['rain']
                if '1h' in rain:
                    rain_fld = round(float(rain['1h']) * 0.03937, 2)
                    weather['rain_rate'] = rain_fld
                    if phase == 'hour' or phase == 'day':
                        self.rain_24h += rain_fld
            weather['rain_today'] = round(self.rain_24h, 2)
            if phase == 'day':
                self.rain_24h = 0.0
        except ValueError as errmsg:
            logging.warning('Error processing OpenWeatherMap response '+str(errmsg), exc_info=True)
            return {}
        if self._too_old('OpenWeatherMap', datetime.fromtimestamp(dtime)):
            return {}
        weather['obs_time'] = datetime.strftime(datetime.fromtimestamp(dtime),'%b %d, %Y %H:%M')
        temperature = main['temp']
        tempcel = (temperature-32)/1.8
        pressure = main['pressure']
        weather['baro'] = format(pressure/33.864, '.2f')
        humidity = main['humidity']
        weather['humidity'] = humidity
        dewpoint = 243.04*(math.log(humidity/100)+((17.625*tempcel)/
          (243.04+tempcel)))/(17.625-math.log(humidity/100)-
          ((17.625*tempcel)/(243.04+tempcel)))
        weather['dewpoint'] = int(dewpoint*1.8+32)
        weather['temperature'] = round(temperature)
        return weather

    def weather_link(self, tide_only):
        #print ('getting weather link')
        if tide_only: return {}
        current_time = datetime.now()
        self.message_time = current_time.strftime(
          self.cons.TIME_FORMAT)
        """Method to get WeatherLink observations for the local area"""
        #
        # Extract weather parameters from WeatherLink json response
        #
        parameters = {
          "api-key": self.cons.WEATHER_LINK_API,
          "station-id": self.cons.WX_LINK_STATION_ID,
          "t": int(time.time())
        }
        parameters = collections.OrderedDict(sorted(parameters.items()))
        apiSecret = self.cons.WEATHER_LINK_API_SECRET
        data = ""
        for key in parameters:
            data = data+key+str(parameters[key])
         #print("data string to hash is: \"{}\"".format(data))
        apiSignature = hmac.new(
            apiSecret.encode('utf-8'),
            data.encode('utf-8'),
            hashlib.sha256
        ).hexdigest()
        #print("API Signature is: \"{}\"".format(apiSignature))
        wxlinkurl = "https://api.weatherlink.com/v2/current/{}?api-key={}&api-signature={}&t={}".format(parameters["station-id"],parameters["api-key"], apiSignature, parameters["t"])
        #print (wxlinkurl)
        try:
            response = requests.get(wxlinkurl, timeout=10)
        except Exception as errmsg:
            if not self.wx_link_report_flag and self.wx_link_error_count > 2:
                pline = ('Network read failure '+
                  'requesting WeatherLink data\n'+str(errmsg))
                logging.warning(pline)
            self.wx_link_error_count += 1
            if self.wx_link_error_count == 5:
                self.wx_link_report_flag = True
                self.report_error('WeatherLink')
            return {}
            
        if str(response) != '<Response [200]>':
            if not self.wx_link_report_flag and self.wx_link_error_count > 2:
                pline = ('Error response from '+
                  'Weather Link network request\n'+str(response))
                logging.warning(pline)
            self.wx_link_error_count += 1
            if self.wx_link_error_count == 5:
                self.wx_link_report_flag = True
                self.report_error('WeatherLink')
            return {}
        else:
            #
            # Log and print success message if error previously reported
            #
            if self.wx_link_report_flag:
                self.wx_link_report_flag = False
                pline = (
                  'Successful Weather Link data request\n'+str(response))
                logging.info(pline)
            #
            # Also provide email and text message success notification if required
            #
            if self.wx_link_error_count >= 5:
                self.report_success(self.wx_link_error_count, 'WeatherLink')
            self.wx_link_error_count = 0
            result=response.json()
            dumpedic = json.dumps(result)
            loadedic = json.loads(dumpedic)
            sense = loadedic['sensors']
            mytime = loadedic['generated_at']
            # generated_at is when WeatherLink made the reply; the
            # reading's own time is the sensor's ts, when present.
            try:
                mytime = sense[0]['data'][0]['ts']
            except (KeyError, IndexError, TypeError):
                pass
            if self._too_old('WeatherLink', datetime.fromtimestamp(mytime)):
                return {}
            obs_time = datetime.fromtimestamp(mytime)            
            obs_time = datetime.strftime(obs_time, '%b %d, %Y %H:%M')

            weather = {
              'temperature': self.val.var_type(sense[0]['data'][0]['temp'], float),
              'humidity': self.val.var_type(sense[0]['data'][0]['hum'], int),
              'heatindex': self.val.var_type(sense[0]['data'][0]['thw_index'], float),
              'baro': round(self.val.var_type(sense[1]['data'][0]['bar_sea_level'], float),2),
              'baro_trend': round(self.val.var_type(sense[1]['data'][0]['bar_trend'], float),3),
              'dewpoint': self.val.var_type(sense[0]['data'][0]['dew_point'], int),
              'wind_speed': self.val.var_type(sense[0]['data'][0]['wind_speed_hi_last_2_min'], int),
              'wind_direction_degrees': self.val.var_type(sense[0]['data'][0]['wind_dir_last'], int),
              'rain_rate': self.val.var_type(sense[0]['data'][0]['rain_rate_last_in'], float),
              'rain_today': self.val.var_type(sense[0]['data'][0]['rainfall_daily_in'], float),
              'wind_gust': self.val.var_type(sense[0]['data'][0]['wind_speed_hi_last_10_min'], int),
              'obs_time': obs_time
              }
            weather['wind_direction_symbol'] = self.deg_to_direction(
                weather['wind_direction_degrees'])
            return weather
        
    def deg_to_direction(self,deg):
        """Convert degrees to compass direction"""
        if deg is None:
            return ''
        directions = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
        indx = int((deg+22.5) // 45) % 8
        return directions[indx]

    def report_error(self, source):
        """Generate email and text notification for weather read errors"""
        for email_recipient in self.cons.ADMIN_EMAIL:
            email_headers = ["From: " + self.cons.BREVO_ADDRESS,
                    f"Subject: {source} Failure",
                    "To: "+email_recipient,"MIME-Versiion:1.0",
                    "Content-Type:text/html"]
            email_headers = "\r\n".join(email_headers)
            text_message = (
            self.message_time+
            f" - 5 consecutive failures requesting {source} data")
            logging.debug (email_headers+' '+text_message)
            self.notify.send_email(email_recipient, email_headers,
              text_message, 1)
        for twilio_phone_recipient in self.cons.ADMIN_TEL_NBRS:
            self.notify.send_SMS(twilio_phone_recipient,
              text_message, 1, self.cons.STATION_LOCATION)
            
    def report_success(self, count, source):
        for email_recipient in self.cons.ADMIN_EMAIL:
            email_headers = [
              "From: " + self.cons.BREVO_ADDRESS,
              f"Subject: {source} Restored",
              "To: "+email_recipient,"MIME-Versiion:1.0",
              "Content-Type:text/html"]
            email_headers = "\r\n".join(email_headers)
            text_message = (
              self.message_time+
              f" - {source} query successful "+
              f"following {str(count)} consecutive failures")
            self.notify.send_email(
              email_recipient,
              email_headers,
              text_message,
              1)
        for twilio_phone_recipient in self.cons.ADMIN_TEL_NBRS:
            self.notify.send_SMS(twilio_phone_recipient,
              text_message, 1, self.cons.STATION_LOCATION)
        pline = f'{source} restored'
        logging.info(pline)

    def ndbc_report_rows(self, filines, station):
        """Every report in an NDBC realtime2 file, oldest first, each as a
        dict in the same units and text format read_NDBC_station() uses
        ('Water Temperature' in degrees F as text, etc.), plus 'ObsTime',
        the report time as local '%Y-%m-%d %H:%M:%S'. A value the buoy
        marked missing ('MM') is ''. Unlike read_NDBC_station()'s current
        report, nothing is carried forward from earlier lines."""
        keys = ('YY','MM','DD','hh','mm','WDIR','WSPD','GST','WVHT','DPD',
                'APD','MWD','PRES','ATMP','WTMP','DEWP','VIS','PTDY','TIDE')
        rows = []
        for inline in filines:
            fields = inline.split()
            if len(fields) < len(keys) or fields[0].startswith('#'):
                continue
            raw = {k: ('' if v == 'MM' else v) for k, v in zip(keys, fields)}
            try:
                utc_dt = datetime.strptime(
                  f"{raw['YY']}-{raw['MM']}-{raw['DD']} {raw['hh']}:{raw['mm']}",
                  '%Y-%m-%d %H:%M')
                local_dt = utc_dt.replace(tzinfo=pytz.utc).astimezone(self.local_tz)
                f = lambda k, conv: conv(float(raw[k])) if raw[k] != '' else ''
                rows.append({
                  'ObsTime': local_dt.strftime('%Y-%m-%d %H:%M:%S'),
                  'DateTime': local_dt.strftime('%b %d, %Y %H:%M'),
                  'Location': station,
                  'Wind Direction': f('WDIR', self.deg_to_direction),
                  'Wind Speed': f('WSPD', lambda v: str(round(v/0.51444,1))),
                  'Wind Gust': f('GST', lambda v: str(round(v/0.51444,1))),
                  'Wave Height': f('WVHT', lambda v: str(round(v*3.28084,1))),
                  'Wave Period': raw['DPD'],
                  'Air Temperature': f('ATMP', lambda v: str(round(v*1.8+32,1))),
                  'Water Temperature': f('WTMP', lambda v: str(round(v*1.8+32,1))),
                  'Wave Direction': f('MWD', lambda v: self.deg_to_direction(int(v))),
                  'Atmospheric Pressure': f('PRES', lambda v: str(round(v*0.02953,2))),
                  })
            except (ValueError, TypeError):
                continue
        rows.sort(key=lambda r: r['ObsTime'])
        return rows

    def read_NDBC_station(self, tide_only):
        #print ('getting NDBC')
        if tide_only: return {}
        stations = self.cons.NDBC_STATIONS
        location = ''

        try:
            ndbc_dict = {
              'DateTime': '',
              'Wind Speed': '',
              'Wind Gust': '',
              'Wind Direction': '',
              'Wave Height': '',
              'Wave Period': '',
              'Air Temperature': '',
              'Water Temperature': '',
              'Wave Direction': '',
              'Visibility': '',
              'Atmospheric Pressure': ''
              }
              
            self.ndbc_history = []
            for station in stations:
                if location != '':
                    location = location+','+station
                else:
                    location = station
                    
                url = f'https://www.ndbc.noaa.gov/data/realtime2/{station}.txt'
                if os.path.exists(f'{station}.txt'):
                    os.remove(f'{station}.txt')
                wget_command = ["wget", "--quiet", url]
                try:
                    subprocess.run(wget_command, check=True)
                    #wget.download(url)
                except Exception as errmsg:
                    if not self.NDBC_report_flag and self.NDBC_error_count > 2:
                        pline = ('Network read failure '+
                            'requesting NDBC data\n'+str(errmsg))
                        logging.warning(pline)
                    self.NDBC_error_count += 1
                    if self.NDBC_error_count == 5:
                        self.NBDC_report_flag = True
                        self.report_error('NDBC')                        
                    return {}
                if self.NDBC_error_count > 5:
                    self.report_success(self.NDBC_error_count, 'NDBC')
                    self.NDBC_report_flag = False
                self.NDBC_error_count = 0

                with open(f'{station}.txt', 'r') as infile:
                    filines = infile.readlines()
                if not self.ndbc_history:
                    self.ndbc_history = self.ndbc_report_rows(filines, station)
                report_dict = dict(
                  YY='',MM='',DD='',hh='',mm='',WDIR='',WSPD='',GST='',WVHT='',DPD='',
                  APD='',MWD='',PRES='',ATMP='',WTMP='',DEWP='',VIS='',PTDY='',TIDE='')  
        
                work_dict = {} 
        
                for indx in range(0,149):
                    lindx = 150-indx
                    inline = filines[lindx]
                    fields = inline.split()
                    for kindx, key in enumerate(report_dict.keys()):
                        if fields[kindx] != 'MM':
                            report_dict[key] = fields[kindx]
        
                report_time = report_dict.get('YY')+'-'+report_dict.get('MM')+'-'+\
                           report_dict.get('DD')+' '+report_dict.get('hh')+':'+\
                           report_dict.get('mm')+':00'
                           
                utc_dt = datetime.strptime(report_time,"%Y-%m-%d %H:%M:%S")
                local_dt = utc_dt.replace(tzinfo=pytz.utc).astimezone(self.local_tz)
                ndbc_time = datetime.strftime(local_dt,'%b %d, %Y %H:%M')
        
                work_dict['DateTime'] = ndbc_time
                work_dict['Location'] = location
                if report_dict.get('ATMP') != '':
                    work_dict['Air Temperature'] = str(round(float(report_dict.get('ATMP'))*1.8+32,1))
                if report_dict.get('WDIR') != '':
                    work_dict['Wind Direction'] = self.deg_to_direction(float(report_dict.get('WDIR')))
                if report_dict.get('WSPD') != '':
                    work_dict['Wind Speed'] = str(round(float(report_dict.get('WSPD'))/0.51444,1))
                if report_dict.get('GST') != '':
                    work_dict['Wind Gust'] = str(round(float(report_dict.get('GST'))/0.51444,1))
                if report_dict.get('WVHT') != '':
                    work_dict['Wave Height'] = str(round(float(report_dict.get('WVHT'))*3.28084,1))
                if report_dict.get('DPD') != '':
                    work_dict['Wave Period'] = str(report_dict.get('DPD'))
                if report_dict.get('MWD') != '':
                    work_dict['Wave Direction'] = self.deg_to_direction(int(str(report_dict.get('MWD'))))
                if report_dict.get('WTMP') != '':
                    work_dict['Water Temperature'] = str(round(float(report_dict.get('WTMP'))*1.8+32,1))
                if report_dict.get('PRES') != '':
                    work_dict['Atmospheric Pressure'] = str(round(float(report_dict.get('PRES'))*0.02953,2))
                if report_dict.get('VIS') != '':
                    work_dict['Visibility'] = str(round(float(report_dict.get('VIS')),1))

                for key in work_dict.keys():
                     ndbc_dict[key] = work_dict[key]
            return ndbc_dict 
        
        except Exception as errmsg:
            print ('tideget: Error attemping to read NDBC data: '+str(errmsg))
            return {}

class GetNOAA:
    """Retrieve tide predictions from the NOAA website"""
    def __init__(self, cons, val):
        self.cons = cons
        self.val = val
        #urllib3.util.connection.allowed_gai_family = socket.AF_INET

    def noaa_tide(self):
        #print ('getting noaa')
        #urllib3.util.connection.allowed_gai_family = socket.AF_INET
        noaa_data = []
        try:
            current_time = datetime.now()
            display_date = current_time.strftime("%b %d, %Y")
            purgetime = current_time - timedelta(days=7)
            pline = 'Issuing new data request to NOAA website'
            logging.info(pline)
            tidetime = current_time - timedelta(hours=36)
            begin = datetime.strftime(tidetime, "%Y%m%d")
            stationid = self.cons.NOAA_STATION
            response = requests.get("https://tidesandcurrents.noaa.gov/"
              "api/datagetter?product=predictions&"
              "application=NOS.COOPS.TAC.WL"
              f"&begin_date={begin}&range=360&datum=MLLW"
              f"&station={stationid}&time_zone=lst_ldt&units=english&"
              "interval=hilo&format=csv", timeout=10)   
            datalist = response.content
            strdata = str(datalist)
            datastr = strdata.split('\\n')
            #print ('noaa response',datastr)
   
            for ent in datastr:
                #print (ent)
                line = ent.split(',')
                this_time = line[0]+":00"
                try:
                    #
                    # skip incorrectly formatted time in the response
                    #
                    thisto = datetime.strptime(
                      this_time,"%Y-%m-%d %H:%M:%S")
                except:
                    continue
                noaa_data.append([this_time,self.val.var_type(line[1], float),line[2]])
            return noaa_data
        except Exception as errmsg:
            logging.warning(' Error obtaining NOAA tide - '+str(errmsg), exc_info=True)
            return []
class ReadSensor:
    """Read sensor reading from serial port"""
    def __init__(self, cons, val):
        import serial
        self.cons = cons
        self.val = val
        # Port name -> open serial.Serial. A port that can't be opened (the
        # LoRa receiver unplugged, or a name other than USB0/USB1) is
        # logged and left out, and read_sensor() returns nothing for it,
        # instead of tide.py failing to start. Reconnect the receiver and
        # restart tide.py to read it again.
        self.ports = {}
        self.trace = bool(getattr(self.cons, 'LORA_TRACE', False))
        # Discard reason -> time it was last logged. A packet discarded
        # for a reason not seen in the last DISCARD_LOG_INTERVAL is logged
        # with its contents, so a sensor whose every packet fails a
        # format check shows up in newtide.log instead of vanishing.
        self._discards_logged = {}
        self.DISCARD_LOG_INTERVAL = 3600
        for port in (self.cons.SERIAL_PORTS or []):
            if port == 'USB0':
                device, baud = '/dev/ttyUSB0', self.cons.USB0_BAUDRATE
            elif port == 'USB1':
                device, baud = '/dev/ttyUSB1', self.cons.USB1_BAUDRATE
            else:
                logging.warning(
                  f"SERIAL_PORTS: unknown port '{port}' (use USB0 or USB1)")
                continue
            try:
                serial_input = serial.Serial(device, f'{baud}', 8, 'N', 1,
                  timeout = 1)
                serial_input.reset_input_buffer()
                self.ports[port] = serial_input
                if self.trace:
                    logging.warning(f'LORA_TRACE: opened {device} at {baud} baud')
            except Exception as errmsg:
                logging.warning(
                  f'Cannot open LoRa receiver on {device}: {errmsg} -- no '
                  f'LoRa readings from it until tide.py is restarted')

    def _discard(self, port, reason, raw):
        """Note why a packet was thrown away: always under LORA_TRACE,
        otherwise the first time in DISCARD_LOG_INTERVAL for each reason."""
        now = time.time()
        last = self._discards_logged.get(reason)
        if self.trace or last is None or now - last >= self.DISCARD_LOG_INTERVAL:
            self._discards_logged[reason] = now
            note = '' if self.trace else ' (logged at most hourly per reason)'
            logging.warning(f'{port}: discarding LoRa packet, {reason}: '
                            f'{raw!r}{note}')
        return {}

    def read_sensor(self, port):

        try:
            data_dict = {}
            serial_input = self.ports.get(port)
            if serial_input is None:
                return data_dict
            if serial_input.in_waiting > 0:
                raw = serial_input.readline()
            else:
                return data_dict
            if self.trace:
                logging.warning(f'LORA_TRACE: {port} received {raw!r}')
            # Only sensor packets -- lines starting with "S" -- are checked
            # and logged when they fail a check. Anything else the receiver
            # prints (its startup banner, [RadioLib] status lines, partial
            # or garbled lines) is dropped without a log entry, shown only
            # under LORA_TRACE.
            text = raw.decode(errors='replace').strip()
            if not text.startswith('S'):
                if self.trace:
                    logging.warning(f'LORA_TRACE: {port} ignored (not a sensor '
                                    f'packet): {raw!r}')
                return {}
            packet = text.split(',')
            reason = None
            for field in packet:
                if field != '' and field[0].isalpha():
                    code = field[0]
                    raw_value = field[1:]
                    # Parsed here rather than with ValType.var_type(), whose
                    # failure value (-99) is also a valid signal strength:
                    # every packet with P-99 used to be thrown away.
                    if not re.fullmatch(r'-?[0-9]+', raw_value):
                        reason = f'field {field!r} is not a whole number'
                        data_dict = {}
                        break
                    this_var = int(raw_value)
                    # Field-specific format/range checks -- catch corruption
                    # WITHIN a field (a dropped or flipped digit), not just
                    # entire fields missing from the packet. Checked against
                    # the raw string (not the parsed int) so a value with
                    # fewer digits than expected due to a lost leading
                    # digit is still caught (int() would silently accept
                    # "459" as 459, losing the length information).
                    # V (battery millivolts) is always 4 digits. A distance
                    # (R/U, mm) may be 3 or 4: a sensor less than a metre
                    # from the water, or a bench test, reads under 1000 mm.
                    # A 4-digit distance that lost a leading digit is then
                    # left to the outlier screen, which rejects the jump.
                    # C, s, t are optional depending on installation and get
                    # no format check here.
                    if code == 'V' and len(raw_value) != 4:
                        reason = f'field {field!r} is not 4 digits'
                        data_dict = {}
                        break
                    # R0: the transmitter found no usable distance (no
                    # samples, or none agreeing) -- checked first so the log
                    # says so rather than reporting a bad length.
                    if (code == 'R' or code == 'U') and this_var == 0:
                        reason = f'field {field!r} is a zero distance'
                        data_dict = {}
                        break
                    if code in ('R', 'U') and len(raw_value) not in (3, 4):
                        reason = f'field {field!r} is not 3 or 4 digits'
                        data_dict = {}
                        break
                    # M, the number of agreeing samples, is 1 to 20, with or
                    # without a leading zero ("M9" or "M09").
                    if code == 'M' and (len(raw_value) not in (1, 2) or not (1 <= this_var <= 20)):
                        reason = f'field {field!r} is not a count from 1 to 20'
                        data_dict = {}
                        break
                    if code == 'S' and not (1 <= this_var <= 3):
                        reason = f'field {field!r} is not slot 1, 2 or 3'
                        data_dict = {}
                        break
                    data_dict[code] = this_var
                else:
                    continue
            else:
                # Loop completed without an early 'break' -- now confirm
                # the required fields actually made it into the packet at
                # all (a garbled transmission can drop a contiguous run of
                # fields entirely, e.g. at low signal strength, while what
                # DOES survive still individually passes the checks above).
                # S/V/M are always required; C/s/t are optional depending
                # on installation; distance (R or U) and signal strength
                # (P or r) each need at least one of their alternates.
                required_singly = {'S', 'V', 'M'}
                has_distance = 'R' in data_dict or 'U' in data_dict
                has_signal = 'P' in data_dict or 'r' in data_dict
                if (not required_singly.issubset(data_dict.keys())
                  or not has_distance or not has_signal):
                    data_dict = self._discard(port,
                      f'incomplete (fields present: {sorted(data_dict.keys())})',
                      raw)
                elif 'S' in data_dict:
                    # LoRa packets have no native Sensor ID field -- look
                    # one up from the station-number table (STATIONn_NUM/
                    # SENSOR_ID/LOCATION in tide.env, parsed into
                    # self.cons.STATION_SENSOR_IDS) so LoRa records get the
                    # same "I" tag Notecard records already carry natively.
                    data_dict['I'] = self.cons.STATION_SENSOR_IDS.get(
                      data_dict['S'], '')
                    if self.trace:
                        logging.warning(f'LORA_TRACE: {port} parsed {data_dict}')
            if reason is not None:
                return self._discard(port, reason, raw)
            return data_dict

        except Exception as errmsg:
            logging.warning('Invalid sensor data '+str(errmsg), exc_info=True)
            

