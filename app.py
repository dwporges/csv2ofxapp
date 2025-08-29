from typing import Generator, Any

import logging
from logging import Logger

import configparser
import os
import sys
import platform
from pathlib import Path
import csv
from uuid import uuid4

from kivy.app import App
from kivy.core.window import Window
from kivy.uix.widget import Widget
from kivy.uix.gridlayout import GridLayout
from kivy.uix.label import Label
from kivy.uix.image import Image
from kivy.uix.button import Button
from kivy.uix.textinput import TextInput
from kivy.lang import Builder
from plyer import filechooser

import itertools as it
from operator import itemgetter
from meza.io import read_csv, IterStringIO
from csv2ofx import utils
from csv2ofx.ofx import OFX


def setup_logger(log_fname='app.log'):
    if platform.system() == 'Windows': # Windows
        log_dir = os.path.join(os.getenv('APPDATA'), 'csv2ofx')
    elif platform.system() == 'Darwin':  # macOS
        log_dir = os.path.join(os.path.expanduser('~'), 'Library', 'Application Support', 'csv2ofx')
    else:  # Linux/Other
        log_dir = os.path.join(os.path.expanduser('~'), '.local', 'share', 'csv2ofx')

    os.makedirs(log_dir, exist_ok=True)

    log_file = os.path.join(log_dir, log_fname)

    logger = logging.getLogger(__name__)
    logger.setLevel(logging.INFO)


    file_handler = logging.FileHandler(log_file)
    formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)


    logger.info(f"APP: Logger initialized. Log file at: {log_file}")



    return logger



class Config():
    def __init__(self, filename: str | os.PathLike='config.ini', logger: Logger=None):
        self.config = configparser.ConfigParser()
        self.config.read(filename)

        # Set logging level
        if logger:
            level = self.get('LOGGING', 'level', 'INFO').upper()
            if level not in ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']:
                logger.warning(f"APP: Invalid logging level in config: {level}. Defaulting to INFO.")
                level = 'INFO'

            logger.setLevel(level)
            logger.info(f"APP: Logging level set to {level}.")


        # Configure mapping
        self.bankname = self.get('BANK DETAILS', 'bankName', 'My Bank')
        self.accountname = self.get('BANK DETAILS', 'accountName', 'My Account')
        self.currency = self.get('BANK DETAILS', 'currency')
        self.dateformat = self.get('FORMAT', 'dateFormat')

        logger.info(f"APP: Configuration loaded: bankname={self.bankname}, accountname={self.accountname}, currency={self.currency}, dateformat={self.dateformat}")



    def get(self, section, option, fallback=None):
        return self.config[section][option] if self.config.has_option(section, option) else fallback


class ConfigError(Exception):
    pass



class CSV2OFXApp(App):

    def build(self):

        self.window = GridLayout()
        self.window.cols = 1
        self.window.size_hint = (1,1)


        if not hasattr(self, 'app_config'):
            raise ConfigError("Config not set. Please ensure 'app.app_config = Config()' is called before running the app.")


        print(type(self.app_config))        
        


        self.mapping = {
            'has_header': False,
            'is_split': False,
            'bank': self.app_config.bankname,
            'account': self.app_config.accountname,
            'currency': self.app_config.currency,
            'date': itemgetter('Date'),
            'type': lambda r: 'credit' if r['In'] != '' else 'debit',
            'amount': lambda r: float(r['In']) if r['In'] != '' else -float(r['Out']), # Amount is negative if money going out, according to OFX standards
            'desc': itemgetter('Details'),
            'notes': itemgetter('Transaction Type'),
            'balance': itemgetter('Balance'),
            'id': itemgetter('UUID'),
            'parse_fmt': self.app_config.dateformat
        }




        # Calls self.fileclick on button click. Main logic is in this function
        filebutton = Button(text='Click here to choose file', size_hint=(1, 10), bold=True, background_color='#00FFCE')
        filebutton.bind(on_press=self.file_click)
        self.window.add_widget(filebutton)

        return self.window
    

    def file_click(self, instance: Button) -> None:

        self.window.add_widget(Label(text='Hello World'))

        self.path = filechooser.open_file(title="Choose a csv file...", 
                                          path=str(Path(__file__).parent.absolute()), 
                                          filters=[("Comma-separated Values", "*.csv")])

        if (self.path is None or self.path == []):
            logger.error(f"APP: Process Terminated: No file selected {self.path}")
            self.get_running_app().stop()

        

        if isinstance(self.path, list) and self.path:
            if os.path.isdir(self.path[0]):
                logger.warning(f"APP: Selected path is a directory: {self.path}")
                self.window.add_widget(Label(text='Error: Selected path is a directory. Please select a valid CSV file.'))
                return



            logger.info(f"APP: File selected: {self.path[0]}")
            self.path = self.path[0]
            self.path_processed = self.path.removesuffix('.csv') + '_processed.csv'
            self.ofx_path = self.path.removesuffix('.csv') + '.ofx'
            logger.info(f"APP: Processed file will be saved as: {self.path_processed}")
            logger.info(f"APP: OFX file will be saved as: {self.ofx_path}")
        else:
            logger.error(f"APP: Invalid file path selected: {self.path}")
            self.window.add_widget(Label(text='Error: Invalid file path selected. Please select a valid CSV file.'))
            return


        self.window.add_widget(Label(text=f'Selected File: {self.path}'))
        self._generate_uuids()
        self._converter()

        self.window.add_widget(Label(text=f'Closing Balance: {self.closing_balance}'))

        self.window.add_widget(Label(text=f'OFX Output: {self.ofx_path}'))
        self.window.add_widget(Label(text=str(self.ofx_output)))


        self._parse_ofx()

        if os.path.exists(self.ofx_path):
            logger.warning(f"APP: OFX file already exists and will be overwritten: {self.ofx_path}")
            os.remove(self.ofx_path)

        with open(self.ofx_path, 'wb') as f:
            f.write(self.ofx_output_parsed)
            logger.info(f"APP: OFX file written successfully: {self.ofx_path}")

        return


    def _converter(self) -> None:

        ofx = OFX(self.mapping)

        records = self._load_csv()
        groups = ofx.gen_groups(records)
        trxns = ofx.gen_trxns(groups)
        cleaned_trxns = ofx.clean_trxns(trxns)
        data = utils.gen_data(cleaned_trxns)
        content = it.chain([ofx.header(), ofx.gen_body(data), ofx.footer()])

        logger.info(f"APP: OFX content generated successfully.")

        for line in IterStringIO(content): # This is used in csv2ofx example to extract the OFX content. It is only one line so will not be overwritten
            self.ofx_output = line

        return
    

    # Need to generate UUIDs for each transaction as Zoho complains if matching transactions appear, e.g. 2 bank charges for same amount
    def _generate_uuids(self) -> None:

        if os.path.exists(self.path_processed):
            os.remove(self.path_processed)

        with open(self.path, 'r') as f:
            reader = csv.reader(f)
            lines = list(reader)
            lines[0].append('UUID')
            balance_index = lines[0].index('Balance')
            self.closing_balance = lines[1][balance_index]
            for line in lines[1:]:
                line.append(str(uuid4()))

        with open(self.path_processed, 'w', newline='') as f:
            writer = csv.writer(f)
            writer.writerows(lines)

        del reader
        del writer

        return


    def _load_csv(self) -> Generator[list | dict | Any, Any, None]:

        if not self.path:
            return None
        
        return read_csv(self.path, has_header=True)


    def _parse_ofx(self) -> None:

        if not isinstance(self.ofx_output, bytes):
            logger.error(f"APP: OFX output is not in bytes format. Type {type(self.ofx_output)}, Output: {self.ofx_output}")
            raise ValueError("OFX output is not in bytes format.")
        

        self.ofx_output_parsed = self.ofx_output.replace(b'&amp', b'&amp;')
        logger.info(f"APP: OFX output parsed successfully.")

        return
    


    def set_config(self, config: Config) -> None:
        self.app_config = config
        return
        




    

if __name__ == '__main__':
    logger = setup_logger()
    logger.info("Application starting.")

    try:
        app_config = Config(logger=logger)

        app = CSV2OFXApp()

        app.set_config(app_config)

        app.run()

    except ConfigError as e:
        logger.error(f"Configuration error: {e}")
        print(f'Fatal Error: Check log file at {logger.handlers[0].baseFilename}')
        sys.exit(1)

