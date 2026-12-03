#!/usr/bin/env python3

# Copyright 2025 Eran Gampel
# Authors:      Eran Gampel , Jorge Hernández Ramírez
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""IBM Cloud Fail Over module.

This module provides functions for handling failover operations in IBM Cloud VPC.
"""
from http.client import HTTPConnection, HTTPSConnection
from importlib.metadata import version as v
from ipaddress import ip_address, ip_network
from json import dumps, loads
from os import environ as env
from re import search
from socket import create_connection, timeout
from subprocess import CalledProcessError, run
from sys import argv, stderr
from typing import Optional, Tuple, Union

class ApiException(Exception):
    """Exception raised for API-related errors.

    This exception is raised when there are errors communicating with
    IBM Cloud APIs or when API operations fail.

    Attributes:
        message (str): Human-readable error message
        code (int, optional): HTTP status code if applicable
    """

    def __init__(self, message: str, code: Optional[int] = None) -> None:
        """Initialize ApiException.

        Args:
            message (str): Error message describing what went wrong
            code (int, optional): HTTP status code if applicable
        """
        self.message = message
        self.code = code
        super().__init__(self.message)

    def __str__(self) -> str:
        """Return string representation of the exception.

        Returns:
            str: Formatted error message with optional status code
        """
        if self.code:
            return f"[{self.code}] {self.message}"
        return self.message

class HAFailOver():
    """IBM Cloud Fail Over handler class.

    This class provides methods for handling failover operations in IBM Cloud VPC.
    """
    API_KEY = "API_KEY"
    DEBUG = "DEBUG"
    EXT_IP_1 = "EXT_IP_1"
    EXT_IP_2 = "EXT_IP_2"
    METADATA_VERSION = "2022-03-01"
    METADATA_HOST = "api.metadata.cloud.ibm.com"
    METADATA_PATH = "/instance_identity/v1/"
    METADATA_INSTACE_PATH = "/metadata/v1/instance"
    METADATA_INSTACE_NETWORK_INT_PATH = "/metadata/v1/instance/network_interfaces"
    METADATA_VNI_PATH = "/metadata/v1/virtual_network_interfaces"
    API_VERSION = "2026-06-01"
    VPC_ID = "VPC_ID"
    VPC_URL = "VPC_URL"
    VSI_LOCAL_AZ = "VSI_LOCAL_AZ"
    ZONE = "ZONE"

    apikey = None
    debug = False
    iam_token = ""
    vpc_url = ""
    vpc_id = ""
    table_id = ""
    route_id = ""
    zone = ""
    next_hop_vsi = ""
    update_next_hop_vsi = ""
    ext_ip_1 = ""
    ext_ip_2 = ""
    vsi_local_az = ""
    local_ip = ""
    interface_name = ""
    vip_addresses: list[str] = []

    def __init__(
        self,
        api_key: Optional[str] = None,
        debug: Optional[bool] = None,
        ext_ip_1: Optional[str] = None,
        ext_ip_2: Optional[str] = None,
        iam_token: Optional[str] = None,
        interface_name: Optional[str] = None,
        vip_addresses: Optional[list[str]] = None,
        vpc_id: Optional[str] = None,
        vpc_url: Optional[str] = None,
        vsi_local_az: Optional[str] = None
    ) -> None:
        """Initialize the HAFailOver instance.

        All parameters are optional and will fall back to environment variables if not provided.
        Constructor parameters take precedence over environment variables.

        Args:
            api_key: IBM Cloud API key (env: API_KEY)
            debug: Enable debug logging (env: DEBUG, default: False)
            ext_ip_1: IP address of first VSI (env: EXT_IP_1)
            ext_ip_2: IP address of second VSI (env: EXT_IP_2)
            iam_token: IAM access token or '@/path/to/file' holding one. A file is re-read
                on every request. Takes precedence over api_key.
            interface_name: Network interface name for VIP addresses
            vip_addresses: List of VIP addresses to assign locally
            vpc_id: VPC ID (env: VPC_ID). Read from instance metadata when empty.
            vpc_url: IBM Cloud VPC regional URL (env: VPC_URL)
            vsi_local_az: Local availability zone (env: VSI_LOCAL_AZ). Read from instance
                metadata when empty.

        Note:
            vpc_url is optional but required for most operations. If not provided via parameter
            or environment variable, operations that require VPC API access will fail.
        """
        self.debug = debug if debug is not None else env.get(self.DEBUG, 'false').lower() in ('true', '1', 'yes', 'on')

        self.logger("--------Constructor---------")
        self.logger(f"--------Version: {v('ibm_cloud_fail_over')}")
        self.logger(f"--------DEBUG Mode: {self.debug}")

        # Set instance variables from parameters or environment variables
        # Parameters take precedence over environment variables
        self.apikey = api_key if api_key is not None else env.get(self.API_KEY)
        self.ext_ip_1 = ext_ip_1 if ext_ip_1 is not None else env.get(self.EXT_IP_1, "")
        self.ext_ip_2 = ext_ip_2 if ext_ip_2 is not None else env.get(self.EXT_IP_2, "")
        self.iam_token = iam_token if iam_token is not None else ""
        self.interface_name = interface_name if interface_name is not None else ""
        self.vip_addresses = vip_addresses if vip_addresses is not None else []
        self.vpc_id = vpc_id if vpc_id is not None else env.get(self.VPC_ID, "")
        self.vpc_url = vpc_url if vpc_url is not None else env.get(self.VPC_URL, "")
        self.vsi_local_az = vsi_local_az if vsi_local_az is not None else env.get(self.VSI_LOCAL_AZ, "")

        # Initialize other instance variables
        self.table_id = ""
        self.route_id = ""
        self.zone = ""
        self.next_hop_vsi = ""
        self.update_next_hop_vsi = ""
        self.local_ip = ""

        self.logger("Configuration loaded:")
        if self.vpc_url:
            self.logger(f"VPC_URL: {self.vpc_url}")

        if self.vpc_id:
            self.logger(f"VPC_ID: {self.vpc_id}")

        if self.vsi_local_az:
            self.logger(f"VSI Local AZ: {self.vsi_local_az}")

        if self.ext_ip_1:
            self.logger(f"External IP 1: {self.ext_ip_1}")

        if self.ext_ip_2:
            self.logger(f"External IP 2: {self.ext_ip_2}")

    def _make_api_request(self, method: str, path: str, headers: Optional[dict] = None, body: Optional[str] = None) -> dict:
        """Make an API request to the VPC API.

        Args:
            method (str): HTTP method (GET, POST, PATCH, DELETE)
            path (str): API path
            headers (dict, optional): Additional headers. Defaults to None.
            body (str, optional): Request body. Defaults to None.

        Returns:
            dict: API response

        Raises:
            ApiException: If the API request fails
        """
        conn = None
        try:
            vpc_host = self.vpc_url.replace('https://', '')
            conn = HTTPSConnection(vpc_host)

            # Set up default headers
            default_headers = {
                'Authorization': self.get_token(),
                'Content-Type': 'application/json',
                'X-IBM-Cloud-API-Version': self.API_VERSION,
                'X-IBM-Cloud-Generation': '2'
            }

            # Merge with additional headers if provided
            if headers:
                default_headers.update(headers)

            # Make the request
            conn.request(method, path, body=body, headers=default_headers)
            response = conn.getresponse()

            # Read and parse response
            response_data = response.read().decode("utf-8")

            # Handle successful responses
            if response.status in [200, 201, 204]:
                # For DELETE operations, 204 No Content is a success
                if response.status == 204:
                    return {}
                return loads(response_data) if response_data else {}

            # Handle error responses - always raise exception for non-success status
            raise ApiException(f"API request failed: {response.status} {response.reason}\nResponse: {response_data}")

        except ApiException:
            raise
        except Exception as e:
            raise ApiException(f"Error making API request: {str(e)}") from e
        finally:
            if conn is not None:
                conn.close()

    def update_vpc_fip(self, cmd: str, vni_id: str, fip_id: str) -> bool:
        """Update floating IP attachment.

        Args:
            cmd (str): 'add' or 'remove'
            vni_id (str): VNI ID
            fip_id (str): Floating IP ID

        Returns:
            bool: True if the operation was successful

        Raises:
            ApiException: If there is an error updating the floating IP
        """
        self.logger("Calling update vpc routing table route method VIP.")
        self.logger(f"VPC ID: {self.vpc_id}")
        self.logger(f"VPC URL: {self.vpc_url}")
        self.logger(f"cmd: {cmd}")

        try:
            if cmd == "remove":
                self._make_api_request(
                    "DELETE",
                    f"/v1/network_interfaces/{vni_id}/floating_ips/{fip_id}?version={self.API_VERSION}&generation=2"
                )
            if cmd == "add":
                self._make_api_request(
                    "PUT",
                    f"/v1/network_interfaces/{vni_id}/floating_ips/{fip_id}?version={self.API_VERSION}&generation=2"
                )
            return True
        except ApiException as e:
            self.logger(f"Error updating floating IP: {e}")
            raise

    def _update_os_iface_vip_addresses(self, cmd: str) -> None:
        """Update local OS network interface VIP addresses.

        Args:
            cmd (str): 'SET' or 'UNSET'

        Raises:
            CalledProcessError: If the ip command fails with a non-recoverable error
        """
        self.logger("Calling update OS routes.")
        self.logger(f"Command: {cmd}")

        valid_vip_addresses = [vip for vip in self.vip_addresses if vip]
        if not valid_vip_addresses:
            return

        op = 'add' if cmd == 'SET' else 'del'

        for vip_address in valid_vip_addresses:
            prefix = vip_address if '/' in vip_address else f'{vip_address}/32'
            result = run(['ip', 'a', op, prefix, 'dev', self.interface_name], check=False)
            if result.returncode == 2:
                self.logger(f"{op} {prefix} {self.interface_name} done previously, continuing")
            elif result.returncode != 0:
                self.logger(f"Error updating OS routes: ip addr {op} {prefix} dev {self.interface_name} returned {result.returncode}")
                raise CalledProcessError(result.returncode, result.args)

    def _route_belongs_to_vips(self, route: dict) -> bool:
        """Check whether a route's destination is one of this resource's VIPs.

        When no vip_addresses are configured (legacy single-VIP usage) every
        route is considered a match, so existing behaviour is unchanged.
        When vip_addresses are set, only routes whose destination equals a VIP
        (a bare address is treated as /32) belong to this resource. This keeps
        two resources that share ext_ip_1/ext_ip_2 from touching each other's routes.

        Args:
            route (dict): Route object from the VPC API

        Returns:
            bool: True if this resource should read/update the route
        """
        vips = [vip for vip in self.vip_addresses if vip]
        if not vips:
            return True
        try:
            destination = ip_network(route["destination"], strict=False)
            return any(
                destination == ip_network(vip if '/' in vip else f'{vip}/32', strict=False)
                for vip in vips)
        except ValueError:
            return False

    def update_vpc_routing_table_route(self, cmd: str, ingress_types: Optional[list] = None) -> str:
        """Update VPC routing table route and optionally manage local OS routes.

        Args:
            cmd (str): 'SET', 'GET', or 'UNSET'
                - 'SET': Update VPC routes and add VIP addresses to local interface
                - 'GET': Return current next hop without making changes
                - 'UNSET': Remove VIP addresses from local interface (no VPC update)
            ingress_types (list, optional): List of ingress types to update. Can include:
                - 'route_internet_ingress'
                - 'route_direct_link_ingress'
                - 'route_transit_gateway_ingress'
                Defaults to ['route_direct_link_ingress', 'route_transit_gateway_ingress', 'route_internet_ingress']

        Returns:
            str: Updated next hop IP address, or empty string for UNSET command

        Raises:
            ApiException: If there is an error updating the routing table route
        """
        self.logger("Calling update vpc routing table route method VIP.")
        self.logger(f"VPC ID: {self.vpc_id}")
        self.logger(f"VPC URL: {self.vpc_url}")
        self.logger(f"VPC self.ext_ip_1: {self.ext_ip_1}")
        self.logger(f"VPC self.ext_ip_2: {self.ext_ip_2}")
        self.logger(f"VPC self.interface_name: {self.interface_name}")
        self.logger(f"VPC self.vip_addresses: {self.vip_addresses}")
        self.logger(f"Command: {cmd}")
        self.logger(f"Ingress types to update: {ingress_types}")

        # Set default ingress types if none provided
        if ingress_types is None:
            ingress_types = ['route_direct_link_ingress', 'route_transit_gateway_ingress', 'route_internet_ingress']
        self.logger(f"Using ingress types: {ingress_types}")

        if cmd == "UNSET":
            self._update_os_iface_vip_addresses(cmd)
            return ''

        try:
            # Get all routing tables
            self.logger("Getting routing tables...")
            list_tables = self._make_api_request(
                "GET",
                f"/v1/vpcs/{self.vpc_id}/routing_tables?version={self.API_VERSION}&generation=2"
            )

            if not list_tables or "routing_tables" not in list_tables:
                raise ApiException(f"No routing tables found for VPC {self.vpc_id}")

            # Process each routing table
            # Note: We process ALL routing tables, not just ingress ones
            # The is_ingress_table flag determines the update strategy:
            # - Ingress tables: routes must be in correct zone, may need delete/recreate
            # - Non-ingress tables: routes can be updated in place regardless of zone
            for table in list_tables["routing_tables"]:
                is_ingress_table = any(table.get(ingress_type) for ingress_type in ingress_types)

                self.logger(f"Processing routing table: {table['name']} (ID: {table['id']}, is_ingress={is_ingress_table})")
                self.logger(f"Table type: internet_ingress={table.get('route_internet_ingress')}, "
                          f"direct_link_ingress={table.get('route_direct_link_ingress')}, "
                          f"transit_gateway_ingress={table.get('route_transit_gateway_ingress')}")
                table_id = table["id"]

                # Get routes for this table
                self.logger(f"Getting routes for table {table_id}...")
                routes = self._make_api_request(
                    "GET",
                    f"/v1/vpcs/{self.vpc_id}/routing_tables/{table_id}/routes?version={self.API_VERSION}&generation=2"
                )["routes"]

                # Process each route
                for route in routes:
                    self.logger(f"Checking route: {route['name']} (ID: {route['id']})")
                    self.logger(f"Route details - destination: {route['destination']}, zone: {route['zone']['name']}, next_hop: {route['next_hop']['address']}")

                    # Only handle routes for this resource's own VIP(s).
                    if not self._route_belongs_to_vips(route):
                        self.logger(f"Skipping route {route['name']}: destination {route['destination']} is not one of {self.vip_addresses}")
                        continue

                    if route["next_hop"]["address"] in [self.ext_ip_1, self.ext_ip_2]:
                        if cmd == "GET":
                            self.logger(f"GET command - returning current next hop: {route['next_hop']['address']}")
                            return route["next_hop"]["address"]

                        self.find_the_current_and_next_hop_ip(route["next_hop"]["address"])

                        if self.update_next_hop_vsi == route["next_hop"]["address"]:
                            # Keep going: the same VIP may have another route (e.g. other zone) that still needs updating.
                            self.logger(f"Route update unnecessary - current hop: {self.next_hop_vsi}, new hop: {self.update_next_hop_vsi}")
                            continue

                        self.logger(f"Route update necessary - current hop: {self.next_hop_vsi}, new hop: {self.update_next_hop_vsi}")

                        # Update or create route based on zone
                        if route["zone"]["name"] == self.vsi_local_az or not is_ingress_table:
                            self.logger(f"Updating existing route in zone {route['zone']['name']}")
                            # Update existing route
                            route_patch = {
                                "advertise": route["advertise"],
                                "name": route["name"],
                                "next_hop": {"address": self.update_next_hop_vsi},
                                "priority": route["priority"]
                            }

                            self.logger(f"Patching route {route['id']} with data: {route_patch}")
                            self._make_api_request(
                                "PATCH",
                                f"/v1/vpcs/{self.vpc_id}/routing_tables/{table_id}/routes/{route['id']}?version={self.API_VERSION}&generation=2",
                                body=dumps(route_patch)
                            )
                            self.logger(f"Successfully updated route {route['id']} to use next hop {self.update_next_hop_vsi}")
                        else:
                            self.logger(f"Route is in different zone ({route['zone']['name']}), creating new route in zone {self.vsi_local_az}")
                            # Delete and create new route
                            self.logger(f"Deleting route {route['id']} from zone {route['zone']['name']}")
                            self._make_api_request(
                                "DELETE",
                                f"/v1/vpcs/{self.vpc_id}/routing_tables/{table_id}/routes/{route['id']}?version={self.API_VERSION}&generation=2"
                            )

                            new_route = {
                                "destination": route["destination"],
                                "zone": {"name": self.vsi_local_az} if self.vsi_local_az else route["zone"],
                                "action": "deliver",
                                "next_hop": {"address": self.update_next_hop_vsi},
                                "name": route["name"],
                                "advertise": route["advertise"]
                            }

                            self.logger(f"Creating new route with data: {new_route}")
                            self._make_api_request(
                                "POST",
                                f"/v1/vpcs/{self.vpc_id}/routing_tables/{table_id}/routes?version={self.API_VERSION}&generation=2",
                                body=dumps(new_route)
                            )
                            self.logger(f"Successfully created new route with next hop {self.update_next_hop_vsi}")

            self.logger(f"Returning updated next hop: {self.update_next_hop_vsi}")
            if cmd == "SET":
                self._update_os_iface_vip_addresses(cmd)
            return self.update_next_hop_vsi

        except ApiException as e:
            self.logger(f"Error updating routing table route: {e}")
            raise

    def get_token(self) -> str:
        """Get authentication token for IBM Cloud API.

        Precedence: iam_token, then apikey, then the trusted profile.

        Returns:
            str: Bearer token for API authentication

        Raises:
            ApiException: If token cannot be retrieved from the IAM token, API key or trusted profile
        """
        if self.iam_token:
            self.logger("------iam token path")
            return self._get_token_from_iam_token()
        if self.apikey:
            self.logger("------apikey path")
            return self._get_token_from_apikey()
        self.logger("------trusted profile path")
        return self._get_token_from_tp()

    def _get_token_from_iam_token(self) -> str:
        """Get the bearer token from the iam_token parameter.

        The parameter is either the token itself or '@/path/to/file'. A file is
        read on every call, so a caller can refresh it while this process runs.
        The token is never logged.

        Returns:
            str: Bearer token

        Raises:
            ApiException: If the file cannot be read or the token is empty
        """
        token = self.iam_token
        if token.startswith("@"):
            path = token[1:]
            try:
                with open(path, encoding="utf-8") as token_file:
                    token = token_file.read()
            except OSError as e:
                raise ApiException(f"Cannot read iam_token file '{path}': {e}") from e
        token = token.strip()
        if not token:
            raise ApiException("iam_token is empty")
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        return f"Bearer {token}"

    def _get_token_from_tp(self) -> str:
        """Get token from trusted profile.

        Returns:
            str: Bearer token

        Raises:
            ApiException: If metadata service is not accessible or token cannot be retrieved
        """
        connection = self._get_metadata_connection()
        if not isinstance(connection, (HTTPConnection, HTTPSConnection)):
            raise ApiException("Metadata service requires HTTP or HTTPS connection")
        return self._get_iam_token_from_tp(connection)

    def _get_iam_token_from_tp(self, connection: Union[HTTPConnection, HTTPSConnection]) -> str:
        """Get IAM token from trusted profile.

        Args:
            connection (Union[HTTPConnection, HTTPSConnection]): HTTP or HTTPS connection to metadata service

        Raises:
            ApiException: If access token cannot be retrieved

        Returns:
            str: Bearer token
        """
        metadata_token = self._get_metadata_token(connection)
        connection.request("POST",
                           self._get_metadata_iam_token_path(),
                           headers=self._get_metadata_headers_iam(metadata_token))
        response = loads(connection.getresponse().read().decode("utf-8"))
        if 'access_token' not in response:
            self.logger(response)
            self.logger('Can not get access token from trusted profile.'
                        'Review if a TP is bound to the instance.')
            raise ApiException('Can not get access token from trusted profile.'
                            'Review if a TP is bound to the instance.')
        return f"Bearer {response['access_token']}"

    def _get_metadata_token(self, connection: Union[HTTPConnection, HTTPSConnection]) -> str:
        """Get metadata token.

        Args:
            connection (Union[HTTPConnection, HTTPSConnection]): HTTP or HTTPS connection to metadata service

        Returns:
            str: Metadata access token
        """
        connection.request("PUT",
                           self._get_metadata_token_path(),
                           body=self._get_metadata_body(),
                           headers=self._get_metadata_headers())
        return loads(connection.getresponse().read().decode("utf-8"))['access_token']

    def _get_metadata_token_path(self) -> str:
        """Get metadata token path.

        Returns:
            str: Metadata token API path
        """
        return f"{self.METADATA_PATH}token?version={self.METADATA_VERSION}"

    def _get_metadata_istance_network_int_path(self) -> str:
        """Get metadata instance network interface path.

        Returns:
            str: Metadata instance network interface API path
        """
        return f"{self.METADATA_INSTACE_NETWORK_INT_PATH}?version={self.METADATA_VERSION}"

    def _get_metadata_vni_path(self) -> str:
        """Get metadata VNI path.

        Returns:
            str: Metadata virtual network interface API path
        """
        return f"{self.METADATA_VNI_PATH}?version={self.METADATA_VERSION}"

    def _get_metadata_istance_path(self) -> str:
        """Get metadata instance path.

        Returns:
            str: Metadata instance API path
        """
        return f"{self.METADATA_INSTACE_PATH}?version={self.METADATA_VERSION}"

    def _get_metadata_iam_token_path(self) -> str:
        """Get metadata IAM token path.

        Returns:
            str: Metadata IAM token API path
        """
        return f"{self.METADATA_PATH}iam_token?version={self.METADATA_VERSION}"

    def _get_metadata_body(self) -> str:
        """Get metadata request body.

        Returns:
            str: JSON string with metadata request body
        """
        return dumps({
            "expires_in": 3600
        })

    def _get_metadata_headers(self) -> dict:
        """Get metadata request headers.

        Returns:
            dict: Headers for metadata API requests
        """
        return {
            'Metadata-Flavor': 'ibm',
            'Accept': 'application/json'
        }

    def _get_metadata_headers_iam(self, metadata_token: str) -> dict:
        """Get metadata IAM request headers.

        Args:
            metadata_token (str): Metadata access token

        Returns:
            dict: Headers for metadata IAM API requests
        """
        headers = self._get_metadata_headers()
        headers['Authorization'] = f"Bearer {metadata_token}"
        return headers

    # TODO (3.10): '|' is an alias for 'Union'. pylint: disable=fixme
    def _get_metadata_connection(self) -> Union[HTTPConnection, HTTPSConnection]:
        """Get metadata service connection.

        Raises:
            ApiException: If metadata service is not accessible

        Returns:
            HTTPConnection | HTTPSConnection: Connection to metadata service
        """
        connection = None
        if self._check_connectivity(self.METADATA_HOST, 80):
            connection = HTTPConnection(self.METADATA_HOST)
        elif self._check_connectivity(self.METADATA_HOST, 443):
            connection = HTTPSConnection(self.METADATA_HOST)
        if connection is None:
            self.logger("Activate metadata at VSI instance please!"
                        "and be sure that a TP is bound to the instance")
            raise ApiException("Activate metadata at VSI instance please!"
                            "and be sure that a TP is bound to the instance")
        return connection

    def _get_token_from_apikey(self) -> str:
        """Get token from API key.

        Returns:
            str: Bearer token

        Raises:
            Exception: If there is an error retrieving the token
        """
        # URL for token
        conn = HTTPSConnection("private.iam.cloud.ibm.com")
        # Payload for retrieving token. Note: An API key will need to be generated and replaced here
        payload = (
            "grant_type=urn%3Aibm%3Aparams%3Aoauth%3Agrant-type%3Aapikey&apikey="
            + (self.apikey or "")
            + "&response_type=cloud_iam"
        )

        # Required headers
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "Cache-Control": "no-cache",
        }

        try:
            # Connect to endpoint for retrieving a token
            conn.request("POST", "/identity/token", payload, headers)

            # Get and read response data
            res = conn.getresponse().read()
            data = res.decode("utf-8")

            # Format response in JSON
            json_res = loads(data)

            # Concatenate token type and token value
            return json_res["token_type"] + " " + json_res["access_token"]

        # If an error happens while retrieving token
        except Exception as error:
            self.logger(f"Error getting token. {error}")
            raise

    def _check_connectivity(self, ip: str, port: int) -> bool:
        """Check connectivity to a host and port.

        Args:
            ip (str): IP address or hostname
            port (int): Port number

        Returns:
            bool: True if connection successful, False otherwise
        """
        try:
            with create_connection((ip, port), 5):
                self.logger(f"Successfully connected to {ip}:{port}")
                return True
        # TODO (3.10): 'timeout' is an alias of TimeoutError. pylint: disable=fixme
        except timeout:
            self.logger(f"Connection to {ip}:{port} timed out.")
        except OSError as e:
            self.logger(f"Failed to connect to {ip}:{port}: {e}")
        return False

    def logger(self, message: str) -> None:
        """Log a message if debug mode is enabled.

        Args:
            message (str): Message to log
        """
        if self.debug:
            print(message, file=stderr)

    @staticmethod
    def _normalize_ip(address: str) -> str:
        """Return the canonical form of an IP address.

        Args:
            address (str): IP address string to normalize

        Returns:
            str: Canonical form of the IP address
        Raises:
            ApiException: If address is not a valid IP address
        """
        try:
            return str(ip_address(address.strip()))
        except ValueError as e:
            raise ApiException(f"Invalid IP address '{address}'") from e

    def get_zone_from_map(self, zone_map: str, required: bool = True) -> str:
        """Get the zone of this node from a zone map.

        The map is 'ip1:zone1;ip2:zone2'. Its keys must be ext_ip_1 and/or ext_ip_2.
        The entry used is the one for local_ip, so both nodes can share one map.
        The whole map is validated, whether or not an entry is used.

        Args:
            zone_map (str): Map of node IP address to zone name
            required (bool, optional): Raise if this node has no entry. Defaults to True.

        Returns:
            str: Zone of this node, or "" if it has no entry and required is False

        Raises:
            ApiException: If the map is malformed, has a key that is not ext_ip_1
                or ext_ip_2, or has no entry for this node and required is True
        """
        zones: dict[str, str] = {}
        for entry in zone_map.split(";"):
            entry = entry.strip()
            if not entry:
                continue
            key, separator, zone = entry.rpartition(":")
            key, zone = key.strip(), zone.strip()
            if not separator or not key or not zone:
                raise ApiException(f"Malformed zone_map entry '{entry}', expected 'ip:zone'")
            key = self._normalize_ip(key)
            if key in zones:
                raise ApiException(f"Duplicate zone_map entry for {key}")
            zones[key] = zone
        if not zones:
            raise ApiException("zone_map has no entries")

        allowed = {self._normalize_ip(ip) for ip in (self.ext_ip_1, self.ext_ip_2) if ip}
        for key in zones:
            if key not in allowed:
                raise ApiException(f"zone_map key {key} is neither ext_ip_1 nor ext_ip_2")

        if self.local_ip and self._normalize_ip(self.local_ip) in zones:
            return zones[self._normalize_ip(self.local_ip)]
        if required:
            raise ApiException(
                "zone_map has no entry for this node; "
                f"local IP is '{self.local_ip}', ext_ip_1 or ext_ip_2 must be assigned to this host")
        return ""

    def set_local_ip(self) -> None:
        """Set local_ip to whichever of ext_ip_1 / ext_ip_2 is assigned to this host.

        Lets route updates point at this node explicitly instead of toggling the
        route to "the other" address, which would move traffic away from this
        node when it is already the active one. If neither address is found,
        local_ip is left unchanged and find_the_current_and_next_hop_ip falls
        back to the toggle behaviour.

        Raises:
            ApiException: If the host's addresses cannot be listed
        """
        try:
            ip_a = run(['ip', 'a'], capture_output=True, text=True, check=True).stdout
        except CalledProcessError as e:
            msg = f'WARN: Unable to list assigned addresses {e}'
            self.logger(msg)
            raise ApiException(msg) from e
        if self.ext_ip_1 and search(f'inet {self.ext_ip_1}/', ip_a):
            self.local_ip = self.ext_ip_1
        elif self.ext_ip_2 and search(f'inet {self.ext_ip_2}/', ip_a):
            self.local_ip = self.ext_ip_2

    def find_the_current_and_next_hop_ip(self, route_address: str) -> None:
        """Find current and next hop IP addresses.

        Sets the instance variables next_hop_vsi and update_next_hop_vsi based on
        the current route address and configured external IPs.

        Args:
            route_address (str): Current route address
        """
        if self.local_ip:
            # Point VPC route to this node explicitly
            self.update_next_hop_vsi = self.local_ip
            self.next_hop_vsi = route_address
        elif route_address == self.ext_ip_1:
            # To be updated with IP address.
            self.update_next_hop_vsi = self.ext_ip_2
            # Current Hop IP address.
            self.next_hop_vsi = self.ext_ip_1
        else:
            # To be updated with IP address.
            self.update_next_hop_vsi = self.ext_ip_1
            # Current IP address.
            self.next_hop_vsi = self.ext_ip_2
        self.logger("Current next hop IP is: " + self.next_hop_vsi)
        self.logger("Update next hop IP to: " + self.update_next_hop_vsi)

    def get_instance_metadata(self) -> dict:
        """Get instance metadata from metadata service.

        Returns:
            dict: Instance metadata including VPC ID, zone, and other instance information

        Raises:
            ApiException: If metadata service is not accessible or token cannot be retrieved
        """
        connection = self._get_metadata_connection()
        if not isinstance(connection, (HTTPConnection, HTTPSConnection)):
            raise ApiException("Metadata service requires HTTP or HTTPS connection")
        metadata_token = self._get_metadata_token(connection)
        connection.request("GET",
                           self._get_metadata_istance_path(),
                           headers=self._get_metadata_headers_iam(metadata_token))
        response = loads(connection.getresponse().read().decode("utf-8"))
        return response

    def get_instance_interface_metadata(self) -> dict:
        """Get instance network interface metadata from metadata service.

        Returns:
            dict: Instance network interface metadata including floating IPs and network configuration

        Raises:
            ApiException: If metadata service is not accessible or token cannot be retrieved
        """
        connection = self._get_metadata_connection()
        if not isinstance(connection, (HTTPConnection, HTTPSConnection)):
            raise ApiException("Metadata service requires HTTP or HTTPS connection")
        metadata_token = self._get_metadata_token(connection)
        connection.request("GET",
                           self._get_metadata_istance_network_int_path(),
                           headers=self._get_metadata_headers_iam(metadata_token))
        response = loads(connection.getresponse().read().decode("utf-8"))
        return response

    def get_vni_metadata(self) -> dict:
        """Get virtual network interface metadata from metadata service.

        Returns:
            dict: Virtual network interface metadata including VNI IDs and configuration

        Raises:
            ApiException: If metadata service is not accessible or token cannot be retrieved
        """
        connection = self._get_metadata_connection()
        if not isinstance(connection, (HTTPConnection, HTTPSConnection)):
            raise ApiException("Metadata service requires HTTP or HTTPS connection")
        metadata_token = self._get_metadata_token(connection)
        connection.request("GET",
                           self._get_metadata_vni_path(),
                           headers=self._get_metadata_headers_iam(metadata_token))
        response = loads(connection.getresponse().read().decode("utf-8"))
        return response

    def get_next_hop_for_cidr(self, cidr: str, api_version: str = "2026-06-01",
                             maturity: Optional[str] = None, generation: str = "2") -> Optional[str]:
        """Get the next hop IP address for a given CIDR in the internet ingress routing table.

        Args:
            cidr (str): The CIDR to search for in routing tables
            api_version (str, optional): API version to use. Defaults to "2026-06-01".
            maturity (str, optional): API maturity level. Defaults to None (omitted for GA APIs).
            generation (str, optional): API generation. Defaults to "2".

        Returns:
            Optional[str]: The next hop IP address for the route matching the CIDR, or None if not found

        Raises:
            ApiException: If there is an error getting the next hop
        """
        self.logger(f"Getting next hop for CIDR: {cidr}")
        self.logger(f"VPC ID: {self.vpc_id}")
        self.logger(f"VPC URL: {self.vpc_url}")

        try:
            # Get all routing tables
            maturity_param = f"&maturity={maturity}" if maturity else ""
            list_tables = self._make_api_request(
                "GET",
                f"/v1/vpcs/{self.vpc_id}/routing_tables?version={api_version}&generation={generation}{maturity_param}"
            )

            if not list_tables or "routing_tables" not in list_tables:
                raise ApiException(f"No routing tables found for VPC {self.vpc_id}")

            # Search through routing tables
            for table in list_tables["routing_tables"]:
                # Check if this is an internet ingress routing table
                if table.get("route_internet_ingress"):
                    self.logger(f"Found internet ingress routing table: {table['name']} (ID: {table['id']})")
                    table_id = table["id"]

                    # Get all routes in this table
                    routes = self._make_api_request(
                        "GET",
                        f"/v1/vpcs/{self.vpc_id}/routing_tables/{table_id}/routes?version={api_version}&generation={generation}{maturity_param}"
                    )["routes"]

                    # Check each route for the CIDR
                    for route in routes:
                        self.logger(f"Checking route: {route['name']} (ID: {route['id']})")
                        self.logger(f"Route destination: {route['destination']}")

                        if route["destination"] == cidr:
                            next_hop = route["next_hop"]["address"]
                            self.logger(f"Found next hop {next_hop} for CIDR {cidr}")
                            return next_hop

            self.logger(f"No route found for CIDR {cidr}")
            return None

        except ApiException as e:
            self.logger(f"Error getting next hop: {e}")
            raise ApiException(f"Error getting next hop: {e}") from e

    def _find_next_hop_in_routes(self, routes: list, cidr: str) -> Optional[str]:
        """Find the next hop IP address in a list of routes for a given CIDR.

        Args:
            routes (list): List of route objects
            cidr (str): The CIDR to find a route for

        Returns:
            Optional[str]: The next hop IP address, or None if not found
        """
        # First try exact CIDR match
        for route in routes:
            if route["destination"] == cidr:
                next_hop = route["next_hop"]["address"]
                self.logger(f"Found exact match for CIDR {cidr} with next hop {next_hop}")
                return next_hop

        # If no exact match, find the smallest prefix that contains the CIDR
        target_network = ip_network(cidr)
        matching_routes = []

        for route in routes:
            try:
                route_network = ip_network(route["destination"])
                # Type narrowing: both must be same IP version for subnet_of
                if type(target_network) is type(route_network):
                    if target_network.subnet_of(route_network):  # type: ignore[arg-type]
                        matching_routes.append((route, route_network.prefixlen))
            except ValueError:
                continue

        if matching_routes:
            # Sort by prefix length (smallest first) and get the first match
            matching_routes.sort(key=lambda x: x[1])
            best_match = matching_routes[0][0]
            next_hop = best_match["next_hop"]["address"]
            self.logger(f"Found prefix match for CIDR {cidr} in {best_match['destination']} with next hop {next_hop}")
            return next_hop

        # If no prefix match, look for default route
        for route in routes:
            if route["destination"] == "0.0.0.0/0":
                next_hop = route["next_hop"]["address"]
                self.logger(f"Using default route for CIDR {cidr} with next hop {next_hop}")
                return next_hop

        return None

    def get_next_hop_for_par(self, range_id: str, api_version: str = "2026-06-01",
                            maturity: Optional[str] = None, generation: str = "2") -> Optional[str]:
        """Get the next hop IP address for a public address range.

        Args:
            range_id (str): The ID of the public address range
            api_version (str, optional): API version to use. Defaults to "2026-06-01".
            maturity (str, optional): API maturity level. Defaults to None (omitted for GA APIs).
            generation (str, optional): API generation. Defaults to "2".

        Returns:
            Optional[str]: The next hop IP address for the route, or None if not found

        Raises:
            ApiException: If there is an error getting the next hop
        """
        self.logger(f"Getting next hop for public address range: {range_id}")

        try:
            # Get the public address range information
            range_info = self.get_public_address_range(range_id, api_version, maturity, generation)

            # Get the CIDR from the range info
            cidr = range_info.get('cidr')
            if not cidr:
                raise ApiException(f"No CIDR found for public address range {range_id}")

            # Get all routing tables
            maturity_param = f"&maturity={maturity}" if maturity else ""
            list_tables = self._make_api_request(
                "GET",
                f"/v1/vpcs/{self.vpc_id}/routing_tables?version={api_version}&generation={generation}{maturity_param}"
            )

            if not list_tables or "routing_tables" not in list_tables:
                raise ApiException(f"No routing tables found for VPC {self.vpc_id}")

            # Search through routing tables
            for table in list_tables["routing_tables"]:
                # Check if this is an internet ingress routing table
                if table.get("route_internet_ingress"):
                    self.logger(f"Found internet ingress routing table: {table['name']} (ID: {table['id']})")
                    table_id = table["id"]

                    # Get all routes in this table
                    routes = self._make_api_request(
                        "GET",
                        f"/v1/vpcs/{self.vpc_id}/routing_tables/{table_id}/routes?version={api_version}&generation={generation}{maturity_param}"
                    )["routes"]

                    # Try to find the next hop using helper method
                    next_hop = self._find_next_hop_in_routes(routes, cidr)
                    if next_hop:
                        return next_hop

            self.logger(f"No matching route found for CIDR {cidr}")
            return None

        except ApiException as e:
            self.logger(f"Error getting next hop for public address range: {e}")
            raise ApiException(f"Error getting next hop for public address range: {e}") from e

    def get_public_address_range(self, range_id: str, api_version: str = "2026-06-01", maturity: Optional[str] = None, generation: str = "2") -> dict:
        """Get information about a public address range.

        Args:
            range_id (str): The ID of the public address range to get
            api_version (str, optional): API version to use. Defaults to "2026-06-01".
            maturity (str, optional): API maturity level. Defaults to None (omitted for GA APIs).
            generation (str, optional): API generation. Defaults to "2".

        Returns:
            dict: The public address range information

        Raises:
            ApiException: If there is an error getting the range
        """
        self.logger("Getting public address range information")
        self.logger(f"Range ID: {range_id}")
        self.logger(f"VPC_URL: {self.vpc_url}")

        try:
            conn = HTTPSConnection(self.vpc_url.replace('https://', ''))
            headers = {
                'Authorization': self.get_token(),
                'Content-Type': 'application/json',
                'X-IBM-Cloud-API-Version': api_version,
                'X-IBM-Cloud-Generation': generation
            }
            # Public Address Range (PAR) GA endpoints do not accept maturity parameter
            if maturity and maturity != "ga":
                headers['X-IBM-Cloud-Maturity'] = maturity
                maturity_param = f"&maturity={maturity}"
            else:
                maturity_param = ""
            conn.request("GET", f"/v1/public_address_ranges/{range_id}?version={api_version}&generation={generation}{maturity_param}", headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                raise ApiException(f"Failed to get public address range: {response.status} {response.reason}")

            range_info = loads(response.read().decode("utf-8"))
            self.logger(f"Range information: {range_info}")
            return range_info
        except Exception as e:
            raise ApiException(f"Unexpected error: {e}") from e

    def _update_range_zone(self, range_id: str, api_version: str, maturity: Optional[str], generation: str) -> dict:
        """Update the zone of a public address range.

        Args:
            range_id: The ID of the public address range to update
            api_version: API version to use
            maturity: API maturity level
            generation: API generation

        Returns:
            dict: The updated public address range information

        Raises:
            ApiException: If there is an error updating the range
        """
        self.logger("Updating public address range target zone")
        conn = HTTPSConnection(self.vpc_url.replace('https://', ''))
        try:
            headers = {
                'Authorization': self.get_token(),
                'Content-Type': 'application/json',
                'X-IBM-Cloud-API-Version': api_version,
                'X-IBM-Cloud-Generation': generation
            }
            # public_address_ranges GA endpoints do not accept maturity parameter
            if maturity and maturity != "ga":
                headers['X-IBM-Cloud-Maturity'] = maturity
                maturity_param = f"&maturity={maturity}"
            else:
                maturity_param = ""
            range_patch_model = {
                "target": {
                    "zone": {
                        "name": self.vsi_local_az
                    }
                }
            }

            self.logger(f"Update range_patch_model: {range_patch_model}")
            conn.request("PATCH",
                        f"/v1/public_address_ranges/{range_id}?version={api_version}&generation={generation}{maturity_param}",
                        body=dumps(range_patch_model),
                        headers=headers)

            response = conn.getresponse()
            if response.status != 200:
                raise ApiException(f"Failed to update public address range: {response.status} {response.reason}")
            updated_range = loads(response.read().decode("utf-8"))
            self.logger(f"Update response: {updated_range}")
            self.logger("Successfully updated public address range")
            return updated_range
        finally:
            conn.close()

    def check_par_zone_compatibility(
        self,
        range_id: str,
        api_version: str = "2026-06-01",
        maturity: Optional[str] = None,
        generation: str = "2"
    ) -> Tuple[bool, str]:
        """Check if the public address range and VSI are in the same zone.

        Args:
            range_id: The ID of the public address range to check
            api_version: API version to use
            maturity: API maturity level
            generation: API generation

        Returns:
            A tuple containing:
                - bool: True if zones match, False otherwise
                - str: Current zone name

        Raises:
            ApiException: If there is an error checking zone compatibility
        """
        self.logger("Checking zone compatibility")
        try:
            range_info = self.get_public_address_range(range_id, api_version, maturity, generation)
            current_zone = range_info.get('target', {}).get('zone', {}).get('name')
            self.logger(f"Current range zone: {current_zone}")
            self.logger(f"VSI local zone: {self.vsi_local_az}")
            zones_match = current_zone == self.vsi_local_az
            return zones_match, current_zone
        except Exception as e:
            self.logger(f"Error checking zone compatibility: {e}")
            raise ApiException(f"Error checking zone compatibility: {e}") from e

    def update_public_address_range(self, range_id: str, api_version: str = "2026-06-01",
                                  maturity: Optional[str] = None, generation: str = "2") -> Optional[dict]:
        """Update the target zone of a public address range to match the VSI's local availability zone.

        Args:
            range_id (str): The ID of the public address range to update
            api_version (str, optional): API version to use. Defaults to "2026-06-01".
            maturity (str, optional): API maturity level. Defaults to None (omitted for GA APIs).
            generation (str, optional): API generation. Defaults to "2".

        Returns:
            dict: The updated public address range information if updated, None if no update needed

        Raises:
            ApiException: If there is an error updating the range
        """
        self.logger("Checking public address range target zone")
        try:
            zones_match, _ = self.check_par_zone_compatibility(range_id, api_version,
                                                             maturity, generation)
            if not zones_match:
                return self._update_range_zone(range_id, api_version, maturity, generation)
            self.logger("No update needed - range already in correct zone")
            return None
        except ApiException as e:
            self.logger(f"Error updating public address range: {e}")
            raise ApiException(f"Error updating public address range: {e}") from e
        except Exception as e:
            self.logger(f"Unexpected error: {e}")
            raise ApiException(f"Unexpected error: {e}") from e

    def check_next_hop_in_internet_ingress(self, next_hop_ip: str) -> bool:
        """Check if a specific next hop IP is used in the internet ingress routing table.

        Args:
            next_hop_ip (str): The next hop IP address to check for

        Returns:
            bool: True if the next hop IP is found in the internet ingress routing table, False otherwise

        Raises:
            ApiException: If there is an error checking the routing tables
        """
        self.logger("Checking next hop in internet ingress routing table")
        self.logger(f"Next hop IP to check: {next_hop_ip}")
        self.logger(f"VPC ID: {self.vpc_id}")
        self.logger(f"VPC URL: {self.vpc_url}")

        try:
            # Get token for authentication
            token = self.get_token()

            # Set up HTTP connection
            vpc_host = self.vpc_url.replace('https://', '')
            conn = HTTPSConnection(vpc_host)

            # Set up headers
            headers = {
                'Authorization': token,
                'Content-Type': 'application/json',
                'X-IBM-Cloud-API-Version': self.API_VERSION,
                'X-IBM-Cloud-Generation': '2'
            }

            # Get all routing tables
            self.logger("Getting routing tables...")
            conn.request("GET", f"/v1/vpcs/{self.vpc_id}/routing_tables?version={self.API_VERSION}&generation=2",
                        headers=headers)
            response = conn.getresponse()

            if response.status != 200:
                raise ApiException(f"Failed to get routing tables: {response.status} {response.reason}")

            list_tables = loads(response.read().decode("utf-8"))

            if not list_tables or "routing_tables" not in list_tables:
                raise ApiException(f"No routing tables found for VPC {self.vpc_id}")

            # Search through routing tables
            for table in list_tables["routing_tables"]:
                # Check if this is an internet ingress routing table
                if table.get("route_internet_ingress"):
                    self.logger(f"Found internet ingress routing table: {table['name']} (ID: {table['id']})")
                    table_id = table["id"]

                    # Get all routes in this table
                    conn.request("GET",
                               f"/v1/vpcs/{self.vpc_id}/routing_tables/{table_id}/routes?version={self.API_VERSION}&generation=2",
                               headers=headers)
                    response = conn.getresponse()

                    if response.status != 200:
                        raise ApiException(f"Failed to get routes: {response.status} {response.reason}")

                    routes = loads(response.read().decode("utf-8"))["routes"]

                    # Check each route for the next hop IP
                    for route in routes:
                        self.logger(f"Checking route: {route['name']} (ID: {route['id']})")
                        self.logger(f"Route next hop: {route['next_hop']['address']}")

                        if route["next_hop"]["address"] == next_hop_ip:
                            self.logger(f"Found matching next hop {next_hop_ip} in route {route['id']}")
                            return True

            self.logger(f"Next hop {next_hop_ip} not found in any internet ingress routing table")
            return False

        except ApiException as e:
            self.logger(f"Error checking next hop in internet ingress routing table: {e}")
            raise ApiException(f"Error checking next hop in internet ingress routing table: {e}") from e
        except Exception as e:
            self.logger(f"Unexpected error: {e}")
            raise ApiException(f"Unexpected error: {e}") from e

def get_next_hop_for_par(range_id: str, vpc_url: str = "", api_key: str = "",
                        api_version: str = "2026-06-01", maturity: Optional[str] = None,
                        generation: str = "2") -> Optional[str]:
    """Get the next hop IP address for a public address range.

    Args:
        range_id (str): The ID of the public address range
        vpc_url (str, optional): IBM Cloud VPC regional URL. Defaults to "".
        api_key (str, optional): IBM Cloud API key. Defaults to "".
        api_version (str, optional): API version to use. Defaults to "2026-06-01".
        maturity (str, optional): API maturity level. Defaults to None (omitted for GA APIs).
        generation (str, optional): API generation. Defaults to "2".

    Returns:
        Optional[str]: The next hop IP address for the route, or None if not found

    Raises:
        ApiException: If there is an error getting the next hop
    """
    ha_fail_over = HAFailOver(
        api_key=api_key,
        vpc_url=vpc_url
    )

    # Get instance metadata to set VPC ID
    instance_metadata = ha_fail_over.get_instance_metadata()
    if "vpc" in instance_metadata:
        ha_fail_over.vpc_id = instance_metadata["vpc"]["id"]

    return ha_fail_over.get_next_hop_for_par(range_id, api_version, maturity, generation)

def fail_over_public_address_range(range_id: str, vpc_url: str = "", api_key: str = "", api_version: str = "2026-06-01",
                                 maturity: Optional[str] = None, generation: str = "2", nexthop_ip_1: str = "", nexthop_ip_2: str = "") -> Optional[dict]:
    """Update the target zone of a public address range to match the VSI's local availability zone.

    Args:
        range_id (str): The ID of the public address range to update
        vpc_url (str, optional): IBM Cloud VPC regional URL. Defaults to "".
        api_key (str, optional): IBM Cloud API key. Defaults to "".
        api_version (str, optional): API version to use. Defaults to "2026-06-01".
        maturity (str, optional): API maturity level. Defaults to None (omitted for GA APIs).
        generation (str, optional): API generation. Defaults to "2".
        nexthop_ip_1 (str, optional): IP address of the first VSI. Defaults to "".
        nexthop_ip_2 (str, optional): IP address of the second VSI. Defaults to "".

    Returns:
        Optional[dict]: The updated public address range information if updated, None if no update needed

    Raises:
        ApiException: If VPC ID cannot be retrieved, required parameters are missing, or there is an error updating the range
    """
    ha_fail_over = HAFailOver(
        api_key=api_key,
        ext_ip_1=nexthop_ip_1,
        ext_ip_2=nexthop_ip_2,
        vpc_url=vpc_url
    )
    ha_fail_over.set_local_ip()

    # Get instance metadata to set VSI local AZ and VPC ID
    instance_metadata = ha_fail_over.get_instance_metadata()
    if "zone" in instance_metadata:
        ha_fail_over.vsi_local_az = instance_metadata["zone"]["name"]
    if "vpc" in instance_metadata:
        ha_fail_over.vpc_id = instance_metadata["vpc"]["id"]
    else:
        raise ApiException("Could not get VPC ID from instance metadata")

    # Verify we have all required information
    if not ha_fail_over.vpc_id:
        raise ApiException("VPC ID is required but not set")
    if not ha_fail_over.vpc_url:
        raise ApiException("VPC URL is required but not set")

    next_hop = ha_fail_over.update_vpc_routing_table_route("SET", ["route_internet_ingress"])
    if next_hop:
        return ha_fail_over.update_public_address_range(range_id, api_version, maturity, generation)
    return None

def fail_over_check_par_zone_compatibility(
    range_id: str,
    vpc_url: str = "",
    api_key: str = "",
    api_version: str = "2026-06-01",
    maturity: str = "ga",
    generation: str = "2"
) -> Tuple[bool, str]:
    """Check if the public address range and VSI are in the same zone.

    Args:
        range_id (str): The ID of the public address range to check
        vpc_url (str, optional): IBM Cloud VPC regional URL. Defaults to "".
        api_key (str, optional): IBM Cloud API key. Defaults to "".
        api_version (str, optional): API version to use. Defaults to "2026-06-01".
        maturity (str, optional): API maturity level. Defaults to "ga".
        generation (str, optional): API generation. Defaults to "2".

    Returns:
        Tuple[bool, str]: A tuple containing:
            - bool: True if zones match, False otherwise
            - str: Current zone name

    Raises:
        ApiException: If there is an error checking zone compatibility
    """
    ha_fail_over = HAFailOver(
        api_key=api_key,
        vpc_url=vpc_url
    )

    instance_metadata = ha_fail_over.get_instance_metadata()
    if "zone" in instance_metadata:
        ha_fail_over.vsi_local_az = instance_metadata["zone"]["name"]

    return ha_fail_over.check_par_zone_compatibility(
        range_id=range_id,
        api_version=api_version,
        maturity=maturity,
        generation=generation
    )

def fail_over(cmd: str) -> str:
    """Execute failover operation.

    Args:
        cmd (str): Command to execute - 'GET' to retrieve current next hop, 'SET' to update routing

    Returns:
        str: Status message indicating the updated custom route

    Raises:
        ApiException: If there is an error during the failover operation
    """
    ha_fail_over = HAFailOver()
    ha_fail_over.set_local_ip()
    made_update = ha_fail_over.update_vpc_routing_table_route(cmd)
    return "Updated Custom Route: " + str(made_update)

def fail_over_fip(cmd: str, vni_id: str, fip_id: str) -> None:
    """Execute floating IP failover.

    Args:
        cmd (str): Command to execute - 'add' to attach or 'remove' to detach floating IP
        vni_id (str): Virtual Network Interface UUID
        fip_id (str): Floating IP UUID

    Raises:
        ApiException: If there is an error updating the floating IP attachment
    """
    ha_fail_over = HAFailOver()
    ha_fail_over.update_vpc_fip(cmd, vni_id, fip_id)

def fail_over_floating_ip_stop(vpc_url: str, vni_id_1: str, vni_id_2: str, fip_id: str, api_key: str = "") -> Tuple[Optional[str], Optional[str]]:
    """Stop floating IP failover by removing the floating IP from the local VNI.

    Args:
        vpc_url (str): IBM Cloud VPC regional URL
        vni_id_1 (str): First Virtual Network Interface ID
        vni_id_2 (str): Second Virtual Network Interface ID
        fip_id (str): Floating IP ID to detach
        api_key (str, optional): IBM Cloud API key. Defaults to "".

    Returns:
        Tuple[Optional[str], Optional[str]]: Tuple containing floating IP ID and IP address, or (None, None) if not found

    Raises:
        ApiException: If there is an error removing the floating IP or accessing metadata
    """
    ha_fail_over = HAFailOver(
        api_key=api_key,
        vpc_url=vpc_url
    )
    vni_metadata = ha_fail_over.get_vni_metadata()
    if "virtual_network_interfaces" in vni_metadata:
        for vni in vni_metadata["virtual_network_interfaces"]:
            if vni["id"] == vni_id_1 or vni["id"] == vni_id_2:
                local_vni_id = vni["id"]
                ha_fail_over.update_vpc_fip("remove", local_vni_id, fip_id)
    return fail_over_get_attached_fip(api_key)

def fail_over_floating_ip_start(vpc_url: str, vni_id_1: str, vni_id_2: str, fip_id: str, api_key: str = "") -> Tuple[Optional[str], Optional[str]]:
    """Start floating IP failover by attaching the floating IP to the local VNI.

    Args:
        vpc_url (str): IBM Cloud VPC regional URL
        vni_id_1 (str): First Virtual Network Interface ID
        vni_id_2 (str): Second Virtual Network Interface ID
        fip_id (str): Floating IP ID to attach
        api_key (str, optional): IBM Cloud API key. Defaults to "".

    Returns:
        Tuple[Optional[str], Optional[str]]: Tuple containing floating IP ID and IP address, or (None, None) if not found

    Raises:
        ApiException: If there is an error attaching the floating IP or accessing metadata
    """
    ha_fail_over = HAFailOver(
        api_key=api_key,
        vpc_url=vpc_url
    )

    # Get VNI metadata directly since we don't use instance metadata
    vni_metadata = ha_fail_over.get_vni_metadata()
    if "virtual_network_interfaces" in vni_metadata:
        for vni in vni_metadata["virtual_network_interfaces"]:
            if vni["id"] == vni_id_1 or vni["id"] == vni_id_2:
                local_vni_id = vni["id"]
                if local_vni_id == vni_id_1:
                    remote_vni_id = vni_id_2
                else:
                    remote_vni_id = vni_id_1
                ha_fail_over.update_vpc_fip("remove", remote_vni_id, fip_id)
                ha_fail_over.update_vpc_fip("add", local_vni_id, fip_id)
    return fail_over_get_attached_fip(api_key)

def fail_over_get_attached_fip(api_key: str) -> Tuple[Optional[str], Optional[str]]:
    """Get attached floating IP information from instance metadata.

    Args:
        api_key (str): IBM Cloud API key

    Returns:
        Tuple[Optional[str], Optional[str]]: Tuple containing floating IP ID and IP address, or (None, None) if not found

    Raises:
        ApiException: If there is an error accessing instance metadata
    """
    ha_fail_over = HAFailOver(
        api_key=api_key
    )
    instance_metadata = ha_fail_over.get_instance_interface_metadata()
    for net_i in instance_metadata["network_interfaces"]:
        for floating_ips in net_i["floating_ips"]:
            attached_fip_id = floating_ips["id"]
            attached_fip_ip = floating_ips["address"]
            return attached_fip_id, attached_fip_ip
    return None , None

def fail_over_cr_vip(
    cmd: str,
    vpc_url: str,
    ext_ip_1: str,
    ext_ip_2: str,
    api_key: str = "",
    interface_name: str = "",
    vip_addresses: str = "",
    iam_token: str = "",
    vpc_id: str = "",
    zone_map: str = "",
) -> str:
    """Execute custom route VIP failover.

    Args:
        cmd (str): Command to execute - 'SET' to update routes and assign VIPs, 'GET' to retrieve current next hop, or 'UNSET' to remove VIPs
        vpc_url (str): IBM Cloud regional VPC URL
        ext_ip_1 (str): IP address of the first VSI
        ext_ip_2 (str): IP address of the second VSI
        api_key (str, optional): IBM Cloud API key. Defaults to "".
        interface_name (str, optional): Local network interface to assign vip_addresses to. Defaults to "".
        vip_addresses (str, optional): Comma-separated VIP addresses to assign locally. Defaults to "".
        iam_token (str, optional): IAM access token, or '@/path/to/file' holding one, for hosts
            without the VPC instance metadata service. A file is re-read on every request.
            Takes precedence over api_key. Defaults to "".
        vpc_id (str, optional): ID of the VPC that owns the routing tables. Read from the
            instance metadata when empty. Defaults to "".
        zone_map (str, optional): Zone of each node, as 'ip1:zone1;ip2:zone2'. The keys must
            be ext_ip_1 and/or ext_ip_2, and the entry for this node is used. The zone is read
            from the instance metadata when empty. Defaults to "".

    Returns:
        str: Next hop IP address

    Raises:
        ApiException: If there is an error during the failover operation or accessing metadata,
            or if zone_map is malformed
    """
    ha_fail_over = HAFailOver(
        api_key=api_key,
        ext_ip_1=ext_ip_1,
        ext_ip_2=ext_ip_2,
        iam_token=iam_token,
        interface_name=interface_name,
        vip_addresses=[v.strip() for v in vip_addresses.split(',') if v.strip()],
        vpc_id=vpc_id,
        vpc_url=vpc_url
    )
    ha_fail_over.set_local_ip()
    if zone_map:
        # The zone is only used when a route is moved, which only SET does.
        ha_fail_over.vsi_local_az = ha_fail_over.get_zone_from_map(zone_map, required=cmd == "SET")
    if not vpc_id or not zone_map:
        instance_metadata = ha_fail_over.get_instance_metadata()
        if not vpc_id and "vpc" in instance_metadata:
            ha_fail_over.vpc_id = instance_metadata["vpc"]["id"]
        if not zone_map and "zone" in instance_metadata:
            ha_fail_over.vsi_local_az = instance_metadata["zone"]["name"]

    next_hop = ha_fail_over.update_vpc_routing_table_route(cmd)
    return next_hop

def fail_over_check_next_hop_internet_ingress(next_hop_ip: str, vpc_url: str = "", api_key: str = "") -> bool:
    """Check if a specific next hop IP is used in the internet ingress routing table.

    Args:
        next_hop_ip (str): The next hop IP address to check for
        vpc_url (str, optional): IBM Cloud VPC regional URL. Defaults to "".
        api_key (str, optional): IBM Cloud API key. Defaults to "".

    Returns:
        bool: True if the next hop IP is found in the internet ingress routing table, False otherwise

    Raises:
        ApiException: If there is an error checking the routing tables
    """
    ha_fail_over = HAFailOver(
        api_key=api_key,
        vpc_url=vpc_url
    )

    # Get instance metadata to set VPC ID
    instance_metadata = ha_fail_over.get_instance_metadata()
    if "vpc" in instance_metadata:
        ha_fail_over.vpc_id = instance_metadata["vpc"]["id"]

    return ha_fail_over.check_next_hop_in_internet_ingress(next_hop_ip)

if __name__ == "__main__":
    if len(argv) > 2:
        if argv[1] == "FIP":
            fail_over_fip(argv[2], argv[3], argv[4])
        elif argv[1] == "ROUTE":
            fail_over(argv[2])
    else:
        print(
            "Error must provide parameter usage: ibm_cloud_pacemaker_fail_over.py ROUTE GET|SET"
        )
        print(f"{argv[0]} [FIP] [CMD add|remove] [VNI_ID] [FIP_ID]\n")
