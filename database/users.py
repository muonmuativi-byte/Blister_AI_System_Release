"""Explicit offline account provisioning: python -m database.users create --username ... --role ..."""
import argparse
import getpass
import warnings
from psycopg2 import IntegrityError, Error
from pydantic import ValidationError
from database.auth import create_user


def main():
    parser = argparse.ArgumentParser(description='Create a SCADA account explicitly; password is never a command argument.')
    parser.add_argument('command',choices=['create'])
    parser.add_argument('--username',required=True)
    parser.add_argument('--role',required=True,choices=['OBSERVER','MANAGER'])
    args=parser.parse_args()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error',getpass.GetPassWarning)
            password=getpass.getpass('Password (12-128 characters): ')
            confirmation=getpass.getpass('Confirm password: ')
        if password != confirmation:
            parser.exit(1,'Passwords do not match. No user created.\n')
        user=create_user(username=args.username,password=password,role=args.role)
    except (getpass.GetPassWarning,EOFError):
        parser.exit(1,'An interactive terminal with hidden password input is required.\n')
    except ValidationError:
        parser.exit(1,'Invalid username, role or password length. No user created.\n')
    except IntegrityError:
        parser.exit(1,'Username already exists or violates a constraint. No user created.\n')
    except Error:
        parser.exit(1,'Database unavailable or schema not ready. No user created.\n')
    print('Created user:',user['username'],'Role:',user['role'])


if __name__=='__main__':
    main()
